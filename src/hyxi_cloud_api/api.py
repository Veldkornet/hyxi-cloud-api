"""HYXI Cloud API Client for retrieving inverter and battery data.

This module is intentionally large: it includes the full ALARM_CODE_MAP,
INTERNAL_ERROR_MAP, and DEVICE_TYPE_MAP reference tables to avoid external
dependencies. Suppress the module-size warning accordingly.
"""  # pylint: disable=too-many-lines

from __future__ import annotations

import asyncio
import base64
import contextlib
import functools
import hashlib
import hmac
import logging
import math
import os
import re
import secrets
import time
import warnings
from collections import defaultdict
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any
from urllib.parse import urlparse

try:
    from datetime import UTC, datetime, timedelta
except ImportError:  # pragma: no cover - unreachable given requires-python >=3.14
    from datetime import datetime, timedelta, timezone

    UTC = timezone.utc  # noqa

import aiohttp


class TokenRejectedError(aiohttp.ClientError):
    """Raised when the HYXI Cloud API rejects an authentication token."""


class TokenRequestError(aiohttp.ClientError):
    """Raised when an API token could not be obtained for a reason other than
    rejected credentials (network failure, non-credential rejection, or a
    malformed token response). Transient: callers may retry."""


class TokenNetworkError(TokenRequestError):
    """Raised on a transport or payload failure of the token request: the
    endpoint could not be reached, or its response was unusable."""


class HyxiAuthError(Exception):
    """Raised when HYXI Cloud rejects the configured access/secret key.

    Deliberately not an aiohttp.ClientError: retrying or falling back to
    cached data cannot fix bad credentials, so this must not be caught by
    handlers meant for transient connection errors.
    """


# Failures where no answer came back from HYXI.
_UNREACHABLE_ERRORS = (aiohttp.ClientConnectionError, TimeoutError)


@dataclass
class _Reach:
    """Whether any request of one poll got an answer from HYXI."""

    answered: bool = False
    # Failed fetches nothing answered, logged once the poll knows whether
    # anything else did.
    unanswered: list[tuple[str, str, str, Exception]] = field(default_factory=list)


# The poll the current task's requests belong to, None outside a poll.
_poll_reach: ContextVar[_Reach | None] = ContextVar("_poll_reach", default=None)


@dataclass(frozen=True)
class DiscoveryResult:
    """Outcome of HyxiApiClient.discover_devices().

    devices maps each serial number in the device inventory to its device
    name, model, device type code and versions. complete is False when some
    plant or parent device could not be listed; previously known devices are
    then kept in the inventory rather than pruned.
    """

    devices: dict[str, dict[str, Any]]
    complete: bool


class AuthorizationType(IntEnum):
    """The authorization HYXI granted an AccessKey, as its token response
    reports in authorizationType."""

    USER = 0
    VPP = 1
    PLANT = 2


def _authorization_type(raw: Any) -> AuthorizationType | None:
    """The AuthorizationType HYXI reported, given as an integer or as its
    digits, or None if it reported none or one not listed there."""
    if isinstance(raw, str) and raw.isascii() and raw.isdigit():
        raw = int(raw)
    if isinstance(raw, int) and not isinstance(raw, bool):
        try:
            return AuthorizationType(raw)
        except ValueError:
            pass
    if raw is not None:
        _LOGGER.debug("HYXI reported an unknown authorizationType: %r", raw)
    return None


class SubscriptionType(IntEnum):
    """The kinds of push subscription HYXI reports in subscribeType."""

    DEVICE_INFO = 1
    REAL_TIME_DATA = 2
    ALARM = 3
    INSTRUCTION_RESULT = 4
    FM_DATA = 5


@dataclass(frozen=True)
class Subscription:
    """A push subscription HYXI holds for the client's credentials.

    subscribe_type is a SubscriptionType member for the types listed there
    (it compares equal to the plain int), the plain int for a type HYXI has
    added since, or None if HYXI's value is not an integer.
    create_time is HYXI's timestamp text as given, without a timezone.
    devices lists the associated device serial numbers; HYXI reports none
    for some subscriptions, such as alarm subscriptions.
    """

    subscribe_code: str
    subscribe_type: int | None
    callback_url: str
    create_time: str
    devices: tuple[str, ...]


@dataclass(frozen=True)
class SubscribeResult:
    """The subscription HYXI made for a subscribe_* call.

    subscribe_code is what cancel_subscription takes; request_id is HYXI's
    identifier of the request, for its support, or None if it gave none.
    """

    subscribe_code: str
    request_id: str | None = None


@dataclass
class FetchState:
    """State object to hold shared data during a device fetch cycle."""

    now: str
    metric_tasks: list = field(default_factory=list)
    discovered_sns: set = field(default_factory=set)
    results: dict = field(default_factory=dict)
    plants: list = field(default_factory=list)
    # Set when a device or sub-device list could not be fetched, so the
    # discovered device set may be missing devices.
    discovery_incomplete: bool = False
    # SNs whose device info comes from the discovery cache this cycle.
    cached_info_sns: set = field(default_factory=set)


_LOGGER = logging.getLogger(__name__)
_battery_device_types = frozenset(
    (
        "INVERTER",
        "HYBRID_INVERTER",
        "STRING_INVERTER",
        "MICRO_INVERTER",
        "ESS",
        "HALO",
        "1",
        "15",
        "16",
        "MICRO_STORAGE_ALL_IN_ONE",
    )
)
_parent_device_types = frozenset(
    (
        "COLLECTOR",
        "DMU",
        "INVERTER",
        "HYBRID_INVERTER",
        "STRING_INVERTER",
        "MICRO_INVERTER",
        "ALL_IN_ONE",
        "MICRO_STORAGE_ALL_IN_ONE",
    )
)
_EMS_DEVICE_TYPES = frozenset(
    (
        "EMS",
        "ENERGY_STORAGE_BATTERY",
        "MICRO_STORAGE_ALL_IN_ONE",
        "15",
        "16",
    )
)
# The Micro ESS/Halo family specifically -- a subset of _EMS_DEVICE_TYPES.
# _EMS_DEVICE_TYPES also includes "ENERGY_STORAGE_BATTERY", a distinct
# standalone-battery-pack category (maps to a different friendly device
# type than Micro ESS in the ha-hyxi-cloud integration) with no evidence
# it shares the gridP-in-Watts quirk below -- keep it out of this narrower
# set so the fixup doesn't get applied speculatively to an unverified
# device category. Derived rather than hand-copied so the two sets can't
# silently drift apart if a new EMS type code is added to one and not the
# other later.
_MICRO_ESS_DEVICE_TYPES = _EMS_DEVICE_TYPES - {"ENERGY_STORAGE_BATTERY"}
# Communication units (collectors/DMUs) report no telemetry of their own;
# queryDeviceInfo is their only live data (e.g. Wi-Fi signal strength).
_COMM_UNIT_DEVICE_TYPES = frozenset(("COLLECTOR", "DMU", "3"))
# queryDeviceInfo fields that change between polls, so a device reporting any
# of them must have its device info fetched every poll.
_LIVE_DEVICE_INFO_KEYS = ("signalIntensity", "signalVal")
_COLLECTOR_FILTER_KEYWORDS = (
    "bat",
    "pv",
    "grid",
    "load",
    "ph1",
    "ph2",
    "ph3",
)

_COLLECTOR_FILTER_REGEX = re.compile(
    "|".join(_COLLECTOR_FILTER_KEYWORDS), re.IGNORECASE
)

_PV_KEYS = tuple((f"pv{i}v", f"pv{i}i", f"pv{i}p") for i in range(1, 5))

_METRICS_EXCLUDED_KEYS = frozenset({"deviceSn", "reportTimestamp", "collectTime"})

# Official HYXI Alarm Code Reference Table
ALARM_CODE_MAP = {
    "704": "The ambient temperature is too high",
    "705": "Low ambient temperature",
    "706": "Inv radiator temperature overheating",
    "768": "Overvoltage alarm",
    "769": "Over temperature alarm",
    "770": "Low temperature alarm",
    "832": "Abnormal alarm of environmental temperature sensor",
    "833": "Inverter temperature sensor abnormal alarm",
    "1088": "AC voltage overvoltage",
    "1089": "Transient Overvoltage in Power Grid",
    "1090": "Power grid overvoltage lasting for 10 minutes",
    "1091": "AC voltage undervoltage",
    "1092": "AC voltage over frequency",
    "1093": "AC voltage underfrequency",
    "1094": "Power grid failure",
    "1095": "Communication overcurrent",
    "1096": "AC instantaneous overcurrent",
    "1097": "Permanent fault of inverter overcurrent",
    "1098": "Inverter output with wave by wave current limiting",
    "1099": "The power grid overvoltage Ctf",
    "1100": "Grid undervoltage Ctf",
    "1101": "Power grid overfrequency Ctf",
    "1102": "Grid underfrequency Ctf",
    "1103": "If a fault occurs, reconnect the Ctf",
    "1104": "10min Power grid overvoltage Cft",
    "1105": "LN short circuit",
    "1106": "AC instantaneous overvoltage",
    "1107": "CBC shutdown",
    "1108": "Grid connected certification: Overvoltage fault in the power grid",
    "1109": "Grid connected certification for under voltage faults in the power grid",
    "1110": "Grid certification: Over frequency fault in the power grid",
    "1111": "Grid connected certification: Underfrequency fault in the power grid",
    "1112": "Continuous grid connection failure fault",
    "1152": "PV1 reverse connection fault",
    "1153": "PV2 reverse connection fault",
    "1154": "PV3 reverse connection fault",
    "1155": "PV4 reverse connection fault",
    "1156": "PV5 reverse connection fault",
    "1157": "PV6 reverse connection fault",
    "1158": "PV7 reverse connection fault",
    "1159": "PV8 reverse connection fault",
    "1160": "PV9 reverse connection fault",
    "1161": "PV10 reverse connection fault",
    "1162": "Reserve 50 routes",
    "1163": "PV1 overcurrent fault",
    "1164": "PV2 overcurrent fault",
    "1165": "PV3 overcurrent fault",
    "1166": "PV4 overcurrent fault",
    "1167": "PV5 overcurrent fault",
    "1168": "PV6 overcurrent fault",
    "1169": "PV7 overcurrent fault",
    "1170": "PV8 overcurrent fault",
    "1171": "PV9 overcurrent fault",
    "1172": "PV10 overcurrent fault",
    "1173": "Reserve 50 routes",
    "1174": "DC busbar voltage overvoltage",
    "1175": "DC instantaneous overvoltage",
    "1176": "DC bus undervoltage",
    "1177": "BDC current instantaneous overcurrent",
    "1178": "Battery charging and discharging overcurrent",
    "1179": "Battery voltage undervoltage",
    "1180": "Battery voltage overvoltage",
    "1181": "PV1 overvoltage",
    "1183": "PV2 overvoltage",
    "1185": "The PV reverse connection is faulty",
    "1186": "PV1 transient overvoltage",
    "1187": "Instantaneous overvoltage of PV2",
    "1188": "PV1 transient overflow",
    "1189": "The PV2 transient overflow",
    "1190": "PV instantaneous overcurrent",
    "1191": "PV3 instantaneous overvoltage",
    "1192": "PV3 instantaneous overcurrent",
    "1193": "PV3 overvoltage",
    "1194": "PV overvoltage level 1 fault",
    "1216": "Leakage current fault",
    "1217": "Insulation impedance fault",
    "1218": "Grounding fault",
    "1219": "High DC component of inverter voltage",
    "1220": "High DC component of inverter current",
    "1222": "AFCI failure",
    "1223": "The BMS communication is faulty",
    "1224": "Battery connection exception",
    "1225": "Ac transient overcurrent",
    "1226": "Fan malfunction",
    "1227": "Grid connected relay fault",
    "1228": "Bypass relay fault",
    "1229": "Off grid port relay fault",
    "1230": "BDC soft start relay fault",
    "1231": "SDSP detects power grid faults",
    "1235": "BDC hardware overcurrent",
    "1236": "Inverter self-test fault",
    "1237": "Leakage current sensor fault",
    "1238": "Synchronization Failure",
    "1239": "12V power supply abnormality",
    "1240": "Continuous startup fault",
    "1241": "AD zero drift correction value error",
    "1242": "Software forced shutdown",
    "1302": "Battery reverse connection fault",
    "1344": "AFCI self-test alarm",
    "1345": "Electricity meter/CT reverse connection alarm",
    "1346": "Electricity meter communication abnormal alarm",
    "1347": "Communication abnormality between main and auxiliary DSP",
    "1348": "Fan alarm",
    "1349": "BDC temperature sensor abnormal alarm",
    "1350": "Boost temperature sensor abnormal alarm",
    "1351": "Inverter over temperature alarm",
    "1352": "Boost over temperature alarm",
    "1355": "Boost under temperature alarm",
    "1356": "DSP under temperature alarm",
    "1357": "ARM communication abnormality",
    "1358": "Inverter over temperature and load drop alarm",
    "1359": "PV voltage overvoltage alarm",
    "1360": "Off grid voltage low alarm",
    "1361": "PVcmd latch alarm",
    "1408": "Communication with the electricity meter",
    "1409": "Communication with batteries",
    "1410": "Overload fault",
    "1411": "Product type error",
    "1412": "AFCI communication failure",
    "1413": "Power level mismatch",
    "1414": "AFCI arc fault",
    "1415": "Insufficient off grid energy supply",
    "1416": "Battery sleep mode",
    "1417": "Battery emergency stop fault",
    "1418": "Optimizer communication failure",
    "1419": "Load point table malfunction",
    "1420": "Off grid overload fault",
    "1421": "Grid overload fault",
    "1422": "Battery not connected to high voltage",
    "1423": "Insufficient Off Grid SOC",
    "1424": "Battery Strong Charging Request",
    "1425": "Continuous overload fault",
    "1426": "Battery over discharge protection alarm",
    "1427": "High voltage protection warning under battery",
    "1428": "Abnormal diesel generator power",
    "1429": "Diesel generator not starting up properly",
    "1430": "Abnormal shutdown of diesel generator",
    "4800": "High ambient temperature",
    "4801": "Low ambient temperature",
    "4864": "Overvoltage alarm",
    "4865": "Over temperature alarm",
    "4866": "Low temperature alarm",
    "4928": "Abnormal alarm of environmental temperature sensor",
    "4929": "Inverter temperature sensor abnormal alarm",
    "5184": "Grid overvoltage/high voltage",
    "5185": "Transient Overvoltage in Power Grid",
    "5186": "10 minute power grid overvoltage",
    "5187": "Power grid undervoltage/low voltage",
    "5188": "Grid Overfrequency/High Frequency",
    "5189": "Under frequency/low frequency of power grid",
    "5190": "Power grid failure",
    "5191": "Inverter overcurrent fault",
    "5192": "Inverter instantaneous overcurrent fault",
    "5193": "Permanent fault of inverter overcurrent",
    "5194": "Inverter output with wave by wave current limiting",
    "5195": "Grid overvoltage Ctf",
    "5196": "Under voltage Ctf of power grid",
    "5197": "Grid Overfrequency Ctf",
    "5198": "Under frequency Ctf of power grid",
    "5199": "Fault reconnection Ctf",
    "5200": "10 minute power grid overvoltage Cft",
    "5201": "LN short circuit",
    "5202": "AC instantaneous overvoltage",
    "5248": "PV1 reverse connection fault",
    "5249": "PV2 reverse connection fault",
    "5250": "PV3 reverse connection fault",
    "5251": "PV4 reverse connection fault",
    "5252": "PV5 reverse connection fault",
    "5253": "PV6 reverse connection fault",
    "5254": "PV7 reverse connection fault",
    "5255": "PV8 reverse connection fault",
    "5256": "PV9 reverse connection fault",
    "5257": "PV10 reverse connection fault",
    "5258": "Reserve 50 routes",
    "5259": "PV1 overcurrent fault",
    "5260": "PV2 overcurrent fault",
    "5261": "PV3 overcurrent fault",
    "5262": "PV4 overcurrent fault",
    "5263": "PV5 overcurrent fault",
    "5264": "PV6 overcurrent fault",
    "5265": "PV7 overcurrent fault",
    "5266": "PV8 overcurrent fault",
    "5267": "PV9 overcurrent fault",
    "5268": "PV10 overcurrent fault",
    "5269": "Reserve 50 routes",
    "5270": "BUS bus average overvoltage",
    "5271": "BUS bus instantaneous overvoltage",
    "5273": "BDC current instantaneous overcurrent",
    "5274": "BDC average current overcurrent",
    "5275": "Battery average low voltage fault",
    "5277": "PV1 overvoltage",
    "5279": "PV2 overvoltage",
    "5281": "PV reverse connection fault",
    "5282": "PV1 instantaneous overvoltage",
    "5283": "PV2 instantaneous overvoltage",
    "5284": "PV1 instantaneous overcurrent",
    "5285": "PV2 instantaneous overcurrent",
    "5286": "PV instantaneous overcurrent",
    "5287": "PV3 instantaneous overvoltage",
    "5288": "PV3 instantaneous overcurrent",
    "5289": "PV3 overvoltage",
    "5312": "Leakage current exceeds the standard",
    "5313": "Low insulation impedance of the system",
    "5314": "Ground wire fault",
    "5315": "High DC component of inverter voltage",
    "5316": "High DC component of inverter current",
    "5322": "Fan malfunction",
    "5324": "Bypass relay fault",
    "5325": "Off grid port relay fault",
    "5326": "BDC soft start relay fault",
    "5327": "SDSP detects power grid faults",
    "5332": "Inverter self-test fault",
    "5333": "Leakage current sensor fault",
    "5334": "Synchronization Failure",
    "5335": "Abnormal 12V power supply",
    "5337": "AD zero drift correction value error",
    "5440": "AFCI self-test alarm",
    "5441": "Electricity meter/CT reverse connection alarm",
    "5442": "Electricity meter communication abnormal alarm",
    "5444": "Fan alarm",
    "5445": "BDC temperature sensor abnormal alarm",
    "5446": "Boost temperature sensor abnormal alarm",
    "5447": "Inverter over temperature alarm",
    "5448": "Boost over temperature alarm",
    "5454": "Inverter over temperature and load drop alarm",
    "5515": "Load point table malfunction",
    "5516": "Off grid overload fault",
    "5517": "Grid overload fault",
    "5518": "Battery not connected to high voltage",
    "5519": "Insufficient Off Grid SOC",
    "5520": "Battery Strong Charging Request",
    "6848": "High ambient temperature",
    "6849": "Low ambient temperature",
    "6850": "Inverter driven overheating",
    "6851": "PV drive overheating",
    "6852": "Environmental temperature is too high",
    "7232": "Certified first level overvoltage of power grid",
    "7233": "Certified secondary overvoltage of power grid",
    "7234": "Grid overvoltage/high voltage level three",
    "7235": "Transient Overvoltage in Power Grid",
    "7236": "Certified power grid overvoltage for ten minutes",
    "7237": "Certified first level undervoltage in the power grid",
    "7238": "Certified power grid level 2 undervoltage",
    "7239": "Power grid undervoltage/low voltage level three",
    "7240": "Certified power grid level one overclocking",
    "7241": "Certified power grid level 2 overclocking",
    "7242": "Certified power grid level one underfrequency",
    "7243": "Certified power grid level 2 underfrequency",
    "7244": "The grid connection conditions are not met",
    "7245": "Grid reconnection conditions not met",
    "7246": "Power grid failure",
    "7247": "Inverter A-phase overcurrent fault",
    "7248": "Inverter B-phase overcurrent fault",
    "7249": "Inverter C-phase overcurrent fault",
    "7250": "Inverter A-phase instantaneous overcurrent fault",
    "7251": "Inverter B-phase instantaneous overcurrent fault",
    "7252": "Inverter C-phase instantaneous overcurrent fault",
    "7256": "Inverter A-phase wave by wave current limiting",
    "7257": "Inverter B-phase wave by wave current limiting",
    "7258": "Inverter C-phase wave by wave current limiting",
    "7259": "LN short circuit",
    "7268": "Inverter voltage overvoltage",
    "7276": "Buckup load phase A overload fault",
    "7277": "Buckup load B-phase overload fault",
    "7278": "Buckup load C-phase overload fault",
    "7280": "Phase angle offset offset",
    "7296": "PV1 reverse connection",
    "7297": "PV2 reverse connection",
    "7298": "Boost3_SV reverse connection fault",
    "7299": "Boost4_SV reverse connection fault",
    "7300": "Boost5_SV reverse connection fault",
    "7301": "Boost6_SV reverse connection fault",
    "7302": "Boost7_SV reverse connection fault",
    "7303": "Boost8_SV reverse connection fault",
    "7304": "Boost9_SV reverse connection fault",
    "7305": "Boost10_SV reverse connection fault",
    "7306": "Boost11_SV reverse connection fault",
    "7307": "Boost12_SV reverse connection fault",
    "7308": "PV1 current overcurrent",
    "7309": "PV2 current overcurrent",
    "7321": "Bus voltage overvoltage",
    "7322": "Upper half bus voltage overvoltage",
    "7323": "Lower half bus voltage overvoltage",
    "7324": "Bus voltage undervoltage",
    "7325": "Upper half bus voltage undervoltage",
    "7326": "Lower half bus voltage undervoltage",
    "7327": "PV1 voltage overvoltage",
    "7328": "PV1 voltage undervoltage",
    "7329": "PV2 voltage overvoltage",
    "7331": "Boost3_SV overvoltage",
    "7333": "Boost4_SV overvoltage",
    "7335": "Boost5_SV overvoltage",
    "7337": "Boost6_SV overvoltage",
    "7338": "Boost6_SV undervoltage",
    "7340": "Boost7_SV undervoltage",
    "7342": "Boost8_SV undervoltage",
    "7344": "Boost9_SV undervoltage",
    "7346": "Boost10_SV undervoltage",
    "7348": "Boost11_SV undervoltage",
    "7359": "Boost7_SV software overcurrent fault",
    "7365": "Leakage current fault",
    "7366": "Insulation impedance fault",
    "7367": "Grounding detection fault",
    "7368": "High DC component of inverter voltage",
    "7369": "Certified DC component first level overcurrent",
    "7371": "AFCI malfunction",
    "7372": "Internal fan malfunction",
    "7374": "Inverter A-phase overcurrent hardware failure",
    "7375": "Inverter B-phase overcurrent hardware failure",
    "7376": "Inverter C-phase overcurrent hardware failure",
    "7377": "Hardware bus voltage overvoltage",
    "7378": "BUS upper half bus overvoltage hardware fault",
    "7379": "BUS lower half bus overvoltage hardware fault",
    "7380": "Hardware PV1 current overcurrent",
    "7381": "Hardware PV2 current overcurrent",
    "7382": "Boost3_SV hardware overcurrent fault",
    "7383": "Boost4_SV hardware overcurrent fault",
    "7384": "Boost5_SV hardware overcurrent fault",
    "7385": "Boost6_SV hardware overcurrent fault",
    "7386": "Boost7_SV hardware overcurrent fault",
    "7387": "Boost8_SV hardware overcurrent fault",
    "7388": "Boost9_SV hardware overcurrent fault",
    "7389": "Boost10_SV hardware overcurrent fault",
    "7390": "Boost11_SV hardware overcurrent fault",
    "7391": "Boost12_SV hardware overcurrent fault",
    "7392": "Inverter self-test fault",
    "7393": "Leakage current sensor fault",
    "7394": "Synchronization Failure",
    "7396": "Continuous startup fault",
    "7397": "AD zero drift correction value error",
    "7399": "Slow start fault",
    "7400": "Authentication Island Trigger",
    "7401": "Overload fault",
    "7411": "Abnormal 1.5V reference voltage",
    "7412": "0.5V reference voltage abnormal",
    "7413": "DSP chip self-test fault",
    "7414": "Real time detection of faults in AC side relay operation",
    "7424": "Bat1 battery overcurrent fault",
    "7425": "Bat1 battery overvoltage fault",
    "7426": "Bat1 battery undervoltage fault",
    "7427": "Bat1 battery hardware overvoltage fault",
    "7428": "Bat1 battery hardware overcurrent fault",
    "7429": "Battery radiator overheating alarm",
    "7430": "Battery radiator under temperature alarm",
    "7431": "Battery relay malfunction",
    "7488": "Communication abnormality between main and auxiliary DSP",
    "7489": "DSP2 communication exception",
    "7491": "Fan alarm",
    "7492": "Inverter over temperature alarm",
    "7493": "Boost over temperature alarm",
    "7494": "DSP over temperature alarm",
    "7495": "Inverter under temperature alarm",
    "7496": "Boost under temperature alarm",
    "7497": "DSP under temperature alarm",
    "7498": "ARM communication abnormality",
    "7499": "Inverter over temperature and load drop alarm",
    "7502": "Temperature alarm",
    "7505": "DC lightning protection",
    "7506": "Communication lightning protection",
    "7552": "Communication with the electricity meter",
    "7553": "Communication with battery",
    "7554": "Overload fault",
    "7555": "Product type error",
    "7556": "AFCI communication failure",
    "7557": "Power level mismatch",
    "7558": "AFCI arc fault",
    "7559": "Insufficient off grid energy supply",
    "7560": "Battery sleep mode",
    "7561": "Battery emergency stop fault",
    "7562": "Optimizer communication failure",
    "7563": "Load point table fault",
    "7564": "Off grid overload fault",
    "7565": "Grid overload fault",
    "7566": "Battery not connected to high voltage",
    "7567": "Insufficient Off Grid SOC",
    "7568": "Battery Strong Charging Request",
    "7570": "Battery overdischarge protection alarm",
    "7581": "ARM slave 2 version mismatch",
    "7582": "ARM slave 3 version mismatch",
    "7583": "ARM Slave 4 Version Mismatch",
    "7584": "ARM slave 5 version mismatch",
    "7585": "ARM Slave 6 Version Mismatch",
    "7586": "ARM slave 7 version mismatch",
    "7596": "Parallel battery parallel failure alarm",
    "7626": "PV1 overload",
    "7660": "Hardware balanced bridge current overcurrent",
    "7662": "Balance bridge overcurrent",
    "8435": "1.5V reference voltage abnormal",
    "8436": "0.5V reference voltage abnormal",
    "8437": "DSP chip self-test fault",
    "8438": "Real time detection of faults in AC side relay operation",
    "9615": "Insufficient Off Grid SOC",
    "9616": "Battery Strong Charging Request",
}

# Official HYXI Authentication & Common Exception Table
INTERNAL_ERROR_MAP = {
    "A000001": "Authentication failed",
    "A000002": "Invalid access token",
    "A000003": "User information does not exist",
    "A000004": "Invalid credentials",
    "A000005": "Signature verification failed",
    "A000006": "Request time differs significantly from server time",
    "A000007": "The length of signature header fields cannot exceed five",
    "A000008": "Refresh token is not supported",
    "A000009": "Invalid refresh_token",
    "A000010": "Token has expired, please obtain a new one",
    "A000011": "Unknown scope, please login again",
    "A000012": "No access permission for this resource",
    "C000001": "Parameter error",
    "C000002": "Request frequency exceeded",
    "C000003": "No HTTP information obtained",
    "C000004": "Request failed, please try again later",
    "C000005": "Unsupported request method",
    "C000006": "User information not found, please re-login or check the token",
    "C000007": "Invalid response data",
    "C000008": "RSA encryption failed",
    "C000009": "RSA decryption failed",
    "C000010": "AES encryption failed",
    "C000011": "AES decryption failed",
    "C999999": "Service exception, please contact the service provide",
}

# Token-endpoint rejection codes that mean the access/secret key itself is
# wrong: authentication failed, unknown user, invalid credentials, and a
# signature mismatch (a wrong secret key).
_CREDENTIAL_REJECTION_CODES = frozenset(
    ("401", "403", "A000001", "A000003", "A000004", "A000005")
)

# Token lifetime assumed when the API sends none or an unusable one, the
# longest lifetime accepted, and how long before expiry to refresh.
_DEFAULT_TOKEN_LIFETIME = 6600
_MAX_TOKEN_LIFETIME = 30 * 86400
_TOKEN_REFRESH_BUFFER = 300

_TOKEN_REJECTION_CODES = frozenset(
    (
        "A000001",
        "A000002",
        "A000003",
        "A000004",
        "A000005",
        "A000006",
        "A000007",
        "A000008",
        "A000009",
        "A000010",
        "A000011",
        "C000006",
    )
)


# Official HYXI Device Type Reference Table
DEVICE_TYPE_MAP = {
    "HYBRID_INVERTER": "Hybrid Inverter",
    "STRING_INVERTER": "String Inverter",
    "MICRO_INVERTER": "Microinverter",
    "OPTIMIZER": "Optimizer",
    "EMS": "Energy Storage System",
    "DMU": "Data Management Unit",
    "COLLECTOR": "Data Communication Stick",
    "METER": "Meter",
    "ENERGY_STORAGE_BATTERY": "Battery",
    "ALL_IN_ONE": "all-in-one machine",
    "AC_BATTERY": "AC Battery",
    "MICRO_STORAGE_ALL_IN_ONE": "Micro ESS",
    # Official Numeric IDs (as seen in getSubDevicePage)
    "1": "Hybrid Inverter",
    "2": "Grid-Connected Inverter",
    "3": "Collector",
    "15": "Micro ESS",
    "16": "Micro ESS",
}

# Most pages followed for one list, in case a response's totalPage is wrong.
_MAX_LIST_PAGES = 50

# Retry configuration
MAX_RETRIES = 3
RETRY_DELAY = 2  # Seconds to wait between retries (multiplied by attempt number)
# Initial delay before retrying full discovery after one that could not list
# every device; doubles while discovery stays incomplete, up to the cache TTL.
INCOMPLETE_DISCOVERY_RETRY = 300

# Precomputed hashes for HMAC signature
_GRANT_TYPE_HASH = hashlib.sha512(b"grantType:1").hexdigest()
_EMPTY_STR_HASH = hashlib.sha512(b"").hexdigest()


def _mark_exception_retrieved(task: asyncio.Task) -> None:
    """Retrieve a finished token refresh's exception.

    Stops asyncio reporting a token error as never retrieved when every
    caller waiting on the refresh was cancelled. Anything other than a token
    error is a bug, so it is logged here rather than dropped.
    """
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None and not isinstance(exc, (HyxiAuthError, TokenRequestError)):
        _LOGGER.error("HYXI token refresh failed unexpectedly", exc_info=exc)


def _is_static_device_info(device_type: str, info_metrics: dict) -> bool:
    """Whether a device's queryDeviceInfo data can be cached and reused on
    later polls: not for communication units or devices reporting a live
    Wi-Fi signal."""
    return device_type not in _COMM_UNIT_DEVICE_TYPES and all(
        info_metrics.get(k) is None for k in _LIVE_DEVICE_INFO_KEYS
    )


def _paging_failure(reason: str) -> dict:
    """A failed response for a paged list the client could not read in full."""
    return {"success": False, "msg": f"incomplete paged list: {reason}"}


def _total_pages(data: dict) -> int:
    """The page count a paged list response reports, or 1 if it has none."""
    try:
        return int(data.get("totalPage") or 1)
    except TypeError, ValueError, OverflowError:
        return 1


def _page_items(data: Any, list_key: str, page: int) -> list | None:
    """The list a page of a paged list response carries, or None if the page
    has no readable list. A first page without the list key is empty."""
    if not isinstance(data, dict):
        return None
    items = data.get(list_key, [] if page == 1 else None)
    return items if isinstance(items, list) else None


# Cache-record fields that queryDeviceInfo supplies, dropped when a device's
# type changes.
_DEVICE_INFO_CACHE_KEYS = ("detailed_model", "info_sw_version", "info_hw_version")


async def _gather(*aws: Awaitable[Any]) -> list[Any]:
    """Like asyncio.gather, but when one awaitable raises, the others are
    cancelled and awaited before the exception propagates, so no work from a
    failed operation outlives it. Unlike asyncio.TaskGroup, the exception
    propagates as itself rather than inside an ExceptionGroup, so callers
    can still catch TokenRejectedError and aiohttp errors directly."""
    tasks = [asyncio.ensure_future(aw) for aw in aws]
    try:
        return await asyncio.gather(*tasks)  # noqa: TID251
    except Exception as err:
        for task in tasks:
            task.cancel()
        for result in await asyncio.gather(*tasks, return_exceptions=True):  # noqa: TID251
            if isinstance(result, Exception) and result is not err:
                _LOGGER.debug(
                    "HYXI request cancelled after %r also failed: %r", err, result
                )
        raise


def _control_skipped(res: dict) -> bool:
    """Whether a control response says HYXI did not forward the command,
    which it reports as a traceId of "SKIPPED" instead of a task id."""
    data = res.get("data")
    return isinstance(data, list) and any(
        isinstance(entry, dict)
        and str(entry.get("traceId", "")).strip().upper() == "SKIPPED"
        for entry in data
    )


def _text(value: Any) -> str | None:
    """value stripped of surrounding spaces, or None if it is not a
    non-blank string."""
    return value.strip() or None if isinstance(value, str) else None


def _subscribe_code(item: Any) -> str | None:
    """The subscription code in one of HYXI's answers or list entries, or
    None if it has none."""
    return _text(item.get("subscribeCode")) if isinstance(item, dict) else None


def _subscription(item: dict) -> Subscription | None:
    """A Subscription from one entry of HYXI's subscription list, or None if
    the entry has no subscription code."""
    code = _subscribe_code(item)
    if code is None:
        return None
    raw_devices = item.get("devices")
    devices = (
        tuple(sn for sn in map(_text, raw_devices) if sn)
        if isinstance(raw_devices, list)
        else ()
    )
    return Subscription(
        subscribe_code=code,
        subscribe_type=_subscription_type(item.get("subscribeType")),
        callback_url=str(item.get("callbackUrl") or ""),
        create_time=str(item.get("createTime") or ""),
        devices=devices,
    )


def _subscription_type(value: Any) -> int | None:
    """subscribeType as a SubscriptionType when known, a plain int for a
    newer type, or None when it is not an integer."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    try:
        return SubscriptionType(value)
    except ValueError:
        return value


def _parse_data_list(data_list: list) -> dict:
    """Extract dataKey and dataValue into a cleaner dictionary."""
    return {
        k: item.get("dataValue")
        for item in data_list
        if isinstance(item, dict) and (k := item.get("dataKey"))
    }


def _parse_ems_kv(data: list) -> dict:
    """Extract prop and value from nested EMS Field KV structure.

    Keys are lowercased to match HA sensor entity key conventions.
    """
    if not isinstance(data, list):
        return {}
    return {
        prop.lower(): item.get("value")
        for module in data
        if isinstance(module, dict)
        for item in module.get("filedKv", ())
        if isinstance(item, dict) and (prop := item.get("prop"))
    }


def _get_f(key: str, data_map: dict, mult: float = 1.0) -> float:
    """Helper to safely extract and multiply float values."""
    try:
        val = data_map.get(key)
        if val is None or val == "":
            return 0.0
        return round(float(val) * mult, 2)
    except ValueError, TypeError:
        return 0.0


def _is_zero(value: float) -> bool:
    """True if `value` is (effectively) zero.

    Callers here always pass a `_get_f` result, which rounds to 2 decimal
    places before returning, so an epsilon comparison and exact equality
    are functionally identical -- this exists so call sites don't compare
    a float against a float literal with `==`/`!=` directly, which
    SonarCloud flags as unsafe in general even though it's safe here.
    """
    return math.isclose(value, 0.0, abs_tol=1e-9)


@functools.lru_cache(maxsize=1024)
def _is_collector_key_allowed(key: str) -> bool:
    """Check if metric key is allowed for Collectors and cache the result."""
    return not _COLLECTOR_FILTER_REGEX.search(key)


def _filter_collector_metrics(m_raw: dict) -> dict:
    """Remove battery/power metrics that shouldn't be present on Collectors."""
    return {k: v for k, v in m_raw.items() if _is_collector_key_allowed(k)}


def _compute_load_metrics(m_raw: dict, derived: dict[str, float]) -> None:
    """Calculate home load metrics."""
    if "ph1Loadp" in m_raw or "ph2Loadp" in m_raw or "ph3Loadp" in m_raw:
        derived["home_load"] = (
            _get_f("ph1Loadp", m_raw)
            + _get_f("ph2Loadp", m_raw)
            + _get_f("ph3Loadp", m_raw)
        )

    if "loadPower" in m_raw or "totalPac" in m_raw:
        derived["load_power_w"] = _get_f("loadPower", m_raw)

        if (
            _is_zero(derived["load_power_w"])
            and m_raw.get("status") == 1
            and "totalPac" in m_raw
        ):
            derived["load_power_w"] = _get_f("totalPac", m_raw)


def _normalize_micro_ess_gridp(m_raw: dict, device_type: str | None) -> None:
    """Normalize `gridP` from Watts to kW in place for Micro ESS/Halo devices.

    Micro ESS/Halo devices (device_type in _MICRO_ESS_DEVICE_TYPES) report
    `gridP` already in Watts on any path that passes the raw API value
    through unconverted -- the REST /api/device/v2/queryDeviceData poll,
    and flat-format real-time push payloads -- unlike every other device
    type, and unlike the nested push format's explicitly self-describing
    `grid.powerW` field (already converted to kW unconditionally by
    _flatten_nested_push_device, regardless of device type). Callers must
    run this before merging `m_raw` into stored metrics or deriving
    grid_import/grid_export from it via _compute_grid_metrics, which
    expects `gridP` in kW.

    See GitHub issue #654 in ha-hyxi-cloud, where a Halo's gridP=811.0
    (matching the magnitude of gridQ/gridAp/batP in the same payload) was
    getting inflated to 811000.0 by the kW->W multiplier below.
    """
    if str(device_type or "") in _MICRO_ESS_DEVICE_TYPES and "gridP" in m_raw:
        try:
            m_raw["gridP"] = float(m_raw["gridP"]) / 1000.0
        except ValueError, TypeError:
            pass


def _normalize_cell_voltages(m_raw: dict) -> None:
    """Normalize `batVch`/`batVcl` to volts (as floats) in place.

    `batVch`/`batVcl` are single-cell max/min voltages; a Li-ion cell sits
    around 2.0-4.4 V. Some firmwares report them in millivolts (a
    HYX-H10K-HT sends `batVch=3203.0`, meaning 3.203 V) while others already
    send volts (a HALO sends `batVch=3.308`). A parsed value in the
    millivolt band for a cell (>10, <10000) is scaled down; anything else --
    already-volts, or an out-of-range value such as a 65535 "no data"
    sentinel -- keeps its magnitude. The pack-level `batV` is a different
    field and is left alone.
    """
    for key in ("batVch", "batVcl"):
        if key in m_raw:
            try:
                value = float(m_raw[key])
            except ValueError, TypeError:
                continue
            m_raw[key] = value / 1000.0 if 10 < value < 10000 else value


def _normalize_cell_temperatures(m_raw: dict, device_type: str | None) -> None:
    """Normalize `batTch`/`batTcl` to degrees Celsius in place for the Micro
    ESS/Halo family.

    `batTch`/`batTcl` are single-cell max/min temperatures. Micro ESS/Halo
    devices report them in tenths of a degree (a HALO sends `batTch=383.0`,
    meaning 38.3 C) while every other device type sends whole degrees (a
    HYX-H10K-HT sends `batTch=25.0`). Scoped by device type rather than by
    magnitude -- unlike the voltage sibling, a tenths value and a whole
    value overlap (70 could be 7.0 C or 70 C), so there is no reliable
    magnitude test. `acSideTemper`/`dcSideTemper`/`tinv` are separate fields
    and are left alone.
    """
    if str(device_type or "") not in _MICRO_ESS_DEVICE_TYPES:
        return
    for key in ("batTch", "batTcl"):
        if key in m_raw:
            try:
                m_raw[key] = float(m_raw[key]) / 10.0
            except ValueError, TypeError:
                pass


# Map discrepancies between the REST queryDeviceData payload and every other
# consumer's naming -- the REST-side counterpart to _PUSH_KEY_MAP below.
_PHASE_AC_KEY_MAP = {
    f"ph{i}Ac{suffix}": f"ph{i}{suffix}" for i in (1, 2, 3) for suffix in "vip"
}


def _normalize_phase_ac_keys(m_raw: dict) -> None:
    """Rename `ph{1,2,3}Ac{v,i,p}` REST keys to the plain `ph{1,2,3}{v,i,p}`
    keys every consumer expects, in place.

    `/api/device/v2/queryDeviceData` reports per-phase AC voltage/current/
    power as `ph1Acv`/`ph1Aci`/`ph1Acp` (and ph2/ph3 equivalents), but the
    real-time push payload's nested `phases.ph{n}` format -- and every
    ph{n}v/ph{n}i/ph{n}p sensor in ha-hyxi-cloud -- uses the un-infixed
    names. Without this rename, a device polled only over REST (no push
    subscription reaching it) never populates its phase voltage/current/
    power sensors, even though the data is right there under the Ac-infixed
    key. `ph{n}Loadp` is untouched -- HYXI never renamed it.
    """
    for src, dst in _PHASE_AC_KEY_MAP.items():
        if src in m_raw:
            m_raw.setdefault(dst, m_raw.pop(src))


def _normalize_raw_metrics(
    m_raw: dict, device_type: str | None, *, skip_gridp: bool = False
) -> None:
    """Apply every in-place unit fixup a freshly-parsed metrics map needs.

    Callers run this before merging `m_raw` into stored metrics or deriving
    from it. `skip_gridp` is for the nested-push path, where `grid.powerW`
    is already converted to kW by `_flatten_nested_push_device`.
    """
    _normalize_phase_ac_keys(m_raw)
    if not skip_gridp:
        _normalize_micro_ess_gridp(m_raw, device_type)
    _normalize_cell_voltages(m_raw)
    _normalize_cell_temperatures(m_raw, device_type)


def _compute_grid_metrics(m_raw: dict, derived: dict[str, float]) -> None:
    """Calculate grid import/export metrics.

    `gridP` is expected in kW here and gets converted to W for the derived
    sensors. Every ingestion path normalizes it to kW before this runs:
    nested push payloads via grid.powerW's own conversion in
    _flatten_nested_push_device, and everything else (REST poll,
    flat-format push) via _normalize_micro_ess_gridp.
    """
    grid = None
    if "gridP" in m_raw and m_raw["gridP"] is not None and m_raw["gridP"] != "":
        grid = _get_f("gridP", m_raw, 1000.0)
    elif "ph1p" in m_raw or "ph2p" in m_raw or "ph3p" in m_raw:
        # Sum up individual phase powers (which are in Watts) to compute grid power fallback
        grid = _get_f("ph1p", m_raw) + _get_f("ph2p", m_raw) + _get_f("ph3p", m_raw)
        # Store the derived gridP back in metrics (in kW to align with API standard format)
        derived["gridP"] = round(grid / 1000.0, 4)

    if grid is not None:
        derived["grid_import"] = abs(grid) if grid < 0 else 0.0
        derived["grid_export"] = grid if grid > 0 else 0.0


def _compute_battery_metrics(
    m_raw: dict, derived: dict[str, float], device_type: str
) -> None:
    """Calculate battery charge/discharge metrics."""
    _compute_battery_power(m_raw, derived, device_type)
    _unify_cumulative_energy_keys(
        m_raw,
        derived,
        total_key="totalEchg",
        alt_key="batCharge",
        total_alias_key="bat_charge_total",
    )
    _unify_cumulative_energy_keys(
        m_raw,
        derived,
        total_key="totalEdchg",
        alt_key="batDisCharge",
        total_alias_key="bat_discharge_total",
    )


def _compute_battery_power(
    m_raw: dict, derived: dict[str, float], device_type: str
) -> None:
    """Derive instantaneous battery charge/discharge power from batP/pbat.

    ALL_IN_ONE: prefer pbat — batP can have an inverted sign convention,
    while pbat is consistently negative-for-charging / positive-for-
    discharging. Other devices: prefer batP (DC terminals), fall back to
    pbat.
    """
    bat_p_dc = _get_f("batP", m_raw)
    pbat = _get_f("pbat", m_raw)
    device_type_str = str(device_type or "")

    if not ("batP" in m_raw or "pbat" in m_raw or device_type_str in _EMS_DEVICE_TYPES):
        return

    if device_type_str == "ALL_IN_ONE":
        power_source = bat_p_dc if _is_zero(pbat) else pbat
    else:
        power_source = pbat if _is_zero(bat_p_dc) else bat_p_dc
    derived["bat_charging"] = abs(power_source) if power_source < 0 else 0.0
    derived["bat_discharging"] = power_source if power_source > 0 else 0.0
    derived["bat_power_dc"] = bat_p_dc


def _is_valid_metric(k: str, m_raw: dict) -> bool:
    """True if `m_raw[k]` is present and not one of the API's null-ish
    sentinel string values ("null", "none", "na", "--").
    """
    v = m_raw.get(k)
    if v is None:
        return False
    if isinstance(v, str):
        v_cleaned = v.strip().lower()
        return bool(v_cleaned and v_cleaned not in ("null", "none", "na", "--"))
    return True


def _unify_cumulative_energy_keys(
    m_raw: dict,
    derived: dict[str, float],
    *,
    total_key: str,
    alt_key: str,
    total_alias_key: str,
) -> None:
    """Unify a cumulative energy telemetry key HYXI reports under two
    different names depending on transport (e.g. "totalEchg" via polling,
    "batCharge" via push), so a consumer only ever needs to read one name.

    `total_alias_key` is the SDK-facing alias for `total_key` (e.g.
    "bat_charge_total"), always derived from `total_key`. When only one
    of `total_key`/`alt_key` is present, its value fills in the other
    too; when both are present, each keeps its own reported value.
    """
    total_val = _get_f(total_key, m_raw) if _is_valid_metric(total_key, m_raw) else None
    alt_val = _get_f(alt_key, m_raw) if _is_valid_metric(alt_key, m_raw) else None

    if total_val is not None:
        derived[total_key] = total_val
        derived[total_alias_key] = total_val
        if alt_val is None:
            derived[alt_key] = total_val

    if alt_val is not None:
        derived[alt_key] = alt_val
        if total_val is None:
            derived[total_key] = alt_val
            derived[total_alias_key] = alt_val


def _compute_pv_metrics(m_raw: dict, derived: dict[str, float]) -> None:
    """Calculate PV string powers."""
    for v_k, i_k, p_k in _PV_KEYS:
        if v_k in m_raw or i_k in m_raw or p_k in m_raw:
            derived[p_k] = _get_f(p_k, m_raw) or round(
                _get_f(v_k, m_raw) * _get_f(i_k, m_raw), 2
            )

    # Derive pv1p from ppv - pv2p when pv1 data is not reported directly
    # (e.g. ALL_IN_ONE devices only report ppv and pv2p).
    # pylint: disable-next=fixme
    # TODO: Investigate whether the API will report pv1p natively for
    # ALL_IN_ONE in a future firmware/cloud update — remove this fallback
    # once pv1p is reported properly.
    if "pv1p" not in derived and "ppv" in m_raw and "pv2p" in derived:
        ppv_total = _get_f("ppv", m_raw)
        derived["pv1p"] = round(max(ppv_total - derived["pv2p"], 0), 2)


def _compute_micro_ess_fallback_metrics(m_raw: dict, derived: dict[str, float]) -> None:
    """Derive standard metrics from Micro ESS specific metrics."""
    if "pvPower" in m_raw and "ppv" not in m_raw:
        derived["ppv"] = _get_f("pvPower", m_raw)

    if "gridF" in m_raw and "f" not in m_raw:
        derived["f"] = _get_f("gridF", m_raw)


def _compute_derived_metrics(m_raw: dict, device_type: str = "") -> dict:
    """Calculate derived metrics from raw metrics map.

    Only keys that have relevant base data in m_raw will be included in the
    resulting dictionary to avoid 'ghost' sensors for unsupported features.
    """
    derived: dict[str, float] = {}

    _compute_load_metrics(m_raw, derived)
    _compute_grid_metrics(m_raw, derived)
    _compute_battery_metrics(m_raw, derived, device_type)
    _compute_pv_metrics(m_raw, derived)
    _compute_micro_ess_fallback_metrics(m_raw, derived)

    return derived


# A pushed reading time further than this from its arrival comes from a
# clock in another time zone: HYXI has stamped readings eight hours behind
# UTC, UTC's wall time read as China time (UTC+8).
_PUSH_CLOCK_TOLERANCE = timedelta(minutes=30)
_PUSH_MAX_CLOCK_OFFSET = timedelta(hours=14)


def _correct_push_clock(reading: datetime, now_utc: datetime) -> datetime:
    """Move a reading time that is a time zone's whole hours off from its
    arrival back to UTC, and never place it after its arrival."""
    offset = now_utc - reading
    if _PUSH_CLOCK_TOLERANCE < abs(offset) <= _PUSH_MAX_CLOCK_OFFSET:
        reading += timedelta(hours=offset // timedelta(hours=1))
    return min(reading, now_utc)


def _read_push_timestamp(device: dict[str, Any]) -> datetime | None:
    """The reading time a push states in collectTime or reportTimestamp."""
    for value, divisor in (
        (device.get("collectTime"), 1.0),
        (device.get("reportTimestamp"), 1000.0),
    ):
        if value is None:
            continue
        try:
            return datetime.fromtimestamp(float(value) / divisor, UTC)
        except ValueError, TypeError, OverflowError, OSError:
            pass
    return None


def _resolve_push_timestamp(device: dict[str, Any], now_utc: datetime) -> datetime:
    """Determine the last_seen timestamp from collectTime or reportTimestamp,
    or the arrival time when neither is usable."""
    reading = _read_push_timestamp(device)
    return now_utc if reading is None else _correct_push_clock(reading, now_utc)


def _held_last_seen(
    existing_metrics: dict[str, dict[str, Any]] | None, sn: str
) -> datetime | None:
    """The time of the reading already held for a device, if known."""
    try:
        held = datetime.fromisoformat((existing_metrics or {})[sn]["last_seen"])
    except KeyError, TypeError, ValueError:
        return None
    return held if held.tzinfo else held.replace(tzinfo=UTC)


def _newest_push_readings(
    data_list: list, now_utc: datetime
) -> dict[str, tuple[datetime, dict, bool]]:
    """Flatten a push's readings and keep each device's newest, as its
    reading time, flat reading and whether its grid power is already kW."""
    newest: dict[str, tuple[datetime, dict, bool]] = {}

    for device in data_list:
        if not isinstance(device, dict):
            continue

        # A nested grid.powerW has already been converted to kW by
        # _flatten_nested_push_device, regardless of device type.
        # Mirror its own condition for running that conversion exactly
        # (not just "a grid dict is present") -- a grid object without
        # a usable powerW (e.g. only frequencyHz) wouldn't trigger it,
        # leaving any gridP that slipped through unconverted and still
        # needing the gridP fixup in _normalize_raw_metrics.
        raw_grid = device.get("grid")
        grid_power_converted = (
            isinstance(raw_grid, dict)
            and "powerW" in raw_grid
            and raw_grid["powerW"] is not None
        )
        device = _flatten_nested_push_device(device)

        sn = device.get("deviceSn")
        if not sn:
            continue

        # A push can carry several readings of a device, out of order.
        last_seen = _resolve_push_timestamp(device, now_utc)
        best = newest.get(sn)
        if best is None or last_seen > best[0]:
            newest[sn] = (last_seen, device, grid_power_converted)

    return newest


def _drop_eps_phase_powers(device: dict[str, Any]) -> None:
    """Remove ph1p..ph3p where they repeat ph1peps..ph3peps: in a flat push
    they report the backup (EPS) port, not the inverter's AC phases that a
    poll reports under the same keys."""
    for i in range(1, 4):
        key, eps_key = f"ph{i}p", f"ph{i}peps"
        if eps_key in device and device.get(key) == device[eps_key]:
            device.pop(key, None)


def _extract_raw_push_metrics(device: dict[str, Any]) -> dict[str, Any]:
    """Extract metrics from flat payload dictionary, stripping metadata/routing keys."""
    raw_metrics: dict[str, Any] = {}
    for k, v in device.items():
        if k in _METRICS_EXCLUDED_KEYS:
            continue
        raw_metrics[k] = v
    return raw_metrics


def _merge_push_metrics(
    sn: str,
    raw_metrics: dict[str, Any],
    device_type: str,
    existing_metrics: dict[str, dict[str, Any]] | None,
) -> dict[str, Any]:
    """Filter collector metrics and merge with existing metrics."""
    if device_type == "COLLECTOR":
        metrics_to_update = _filter_collector_metrics(raw_metrics)
    else:
        metrics_to_update = raw_metrics.copy()

    merged_metrics: dict[str, Any] = {}
    if existing_metrics and sn in existing_metrics:
        # Copy existing to avoid mutating caller's dictionary directly
        merged_metrics = dict(existing_metrics[sn])

    for k, v in metrics_to_update.items():
        if v is not None:
            merged_metrics[k] = v

    return merged_metrics


def _flatten_nested_push_device(device: dict) -> dict:
    """Flatten a nested push device payload into the flat layout expected by the SDK."""
    flat: dict = {}
    _flatten_record_section(device, flat)
    _copy_primitive_root_keys(device, flat)
    _flatten_system_section(device, flat)
    _flatten_ac_section(device, flat)
    _flatten_pv_section(device, flat)
    _flatten_battery_section(device, flat)
    _flatten_dc_bus_section(device, flat)
    _flatten_temperatures_section(device, flat)
    _flatten_phases_section(device, flat)
    _flatten_grid_section(device, flat)
    _copy_remaining_root_keys(device, flat)
    if not isinstance(device.get("phases"), dict):
        _drop_eps_phase_powers(flat)
    return flat


# Map discrepancies between Flat Push payload and Flat Pull payload
_PUSH_KEY_MAP = {
    "gridEin": "totalEnt",
    "gridEIn": "totalEnt",
    "gridEout": "totalEpt",
    "gridEOut": "totalEpt",
}


def _flatten_record_section(device: dict, flat: dict) -> None:
    """deviceSn, collectTime (ms epoch -> s), parentSn, deviceState."""
    if "record" not in device or not isinstance(device["record"], dict):
        return
    rec = device["record"]
    if "deviceSn" in rec:
        flat["deviceSn"] = rec["deviceSn"]
    if "collectTime" in rec:
        try:
            flat["collectTime"] = float(rec["collectTime"]) / 1000.0
        except ValueError, TypeError:
            flat["collectTime"] = rec["collectTime"]
    if "parentSn" in rec:
        flat["parentSn"] = rec["parentSn"]
    if "deviceState" in rec:
        flat["deviceState"] = rec["deviceState"]


def _normalize_root_collect_time(v):
    """Convert a root-level collectTime to seconds if it looks like an ms epoch, otherwise return it unchanged."""
    try:
        num_val = float(v)
    except ValueError, TypeError:
        return v
    return num_val / 1000.0 if num_val > 10000000000 else v


def _copy_primitive_root_keys(device: dict, flat: dict) -> None:
    """Copy all root-level keys that are primitive types (support new flat format)."""
    for k, v in device.items():
        if not isinstance(v, dict) and not isinstance(v, list) and v is not None:
            # Normalize push metric names to match pull metric names
            mapped_k = _PUSH_KEY_MAP.get(k, k)
            flat[mapped_k] = (
                _normalize_root_collect_time(v) if mapped_k == "collectTime" else v
            )


def _flatten_system_section(device: dict, flat: dict) -> None:
    """workMode."""
    if "system" not in device or not isinstance(device["system"], dict):
        return
    sys_info = device["system"]
    if "workMode" in sys_info:
        flat["workMode"] = sys_info["workMode"]


def _flatten_ac_section(device: dict, flat: dict) -> None:
    """f, acP, acE."""
    if "ac" not in device or not isinstance(device["ac"], dict):
        return
    ac_info = device["ac"]
    if "frequencyHz" in ac_info:
        flat["f"] = ac_info["frequencyHz"]
    if "powerW" in ac_info:
        flat["acP"] = ac_info["powerW"]
    if "energyKwh" in ac_info:
        flat["acE"] = ac_info["energyKwh"]


def _flatten_pv_string(pvi: dict, i: int, flat: dict) -> None:
    """voltageV/currentA/powerW for one pv1..pv4 string."""
    if "voltageV" in pvi:
        flat[f"pv{i}v"] = pvi["voltageV"]
    if "currentA" in pvi:
        flat[f"pv{i}i"] = pvi["currentA"]
    if "powerW" in pvi:
        flat[f"pv{i}p"] = pvi["powerW"]


def _flatten_pv_section(device: dict, flat: dict) -> None:
    """ppv, plus per-string pv1v/pv1i/pv1p .. pv4v/pv4i/pv4p."""
    if "pv" not in device or not isinstance(device["pv"], dict):
        return
    pv_info = device["pv"]
    if "totalPowerW" in pv_info:
        flat["ppv"] = pv_info["totalPowerW"]
    for i in range(1, 5):
        pv_key = f"pv{i}"
        if pv_key in pv_info and isinstance(pv_info[pv_key], dict):
            _flatten_pv_string(pv_info[pv_key], i, flat)


def _flatten_battery_section(device: dict, flat: dict) -> None:
    """batSn, batCap, batSoc, batSoh, batP, pbat, batV, batI, batCharge,
    batDisCharge, plus the temperature/limits/cellVoltage sub-sections.
    """
    if "battery" not in device or not isinstance(device["battery"], dict):
        return
    bat = device["battery"]
    if "serialNumber" in bat:
        flat["batSn"] = bat["serialNumber"]
    if "capacityKwh" in bat:
        flat["batCap"] = bat["capacityKwh"]
    if "socPercent" in bat:
        flat["batSoc"] = bat["socPercent"]
    if "sohPercent" in bat:
        flat["batSoh"] = bat["sohPercent"]
    if "powerW" in bat:
        flat["batP"] = bat["powerW"]
    if "pbatW" in bat:
        flat["pbat"] = bat["pbatW"]
    if "voltageV" in bat:
        flat["batV"] = bat["voltageV"]
    if "currentA" in bat:
        flat["batI"] = bat["currentA"]
    if "chargeEnergyKwh" in bat:
        flat["batCharge"] = bat["chargeEnergyKwh"]
    if "dischargeEnergyKwh" in bat:
        flat["batDisCharge"] = bat["dischargeEnergyKwh"]

    _flatten_battery_temperature(bat, flat)
    _flatten_battery_limits(bat, flat)
    _flatten_battery_cell_voltage(bat, flat)


def _flatten_battery_temperature(bat: dict, flat: dict) -> None:
    """batTch, batTcl."""
    if "temperature" not in bat or not isinstance(bat["temperature"], dict):
        return
    btemp = bat["temperature"]
    if "chargeTempC" in btemp:
        flat["batTch"] = btemp["chargeTempC"]
    if "cellLowTempC" in btemp:
        flat["batTcl"] = btemp["cellLowTempC"]


def _flatten_battery_limits(bat: dict, flat: dict) -> None:
    """maxChargePower, maxDischargePower."""
    if "limits" not in bat or not isinstance(bat["limits"], dict):
        return
    blim = bat["limits"]
    if "maxChargePowerW" in blim:
        flat["maxChargePower"] = blim["maxChargePowerW"]
    if "maxDischargePowerW" in blim:
        flat["maxDischargePower"] = blim["maxDischargePowerW"]


def _flatten_battery_cell_voltage(bat: dict, flat: dict) -> None:
    """batVcl, batVch."""
    if "cellVoltage" not in bat or not isinstance(bat["cellVoltage"], dict):
        return
    bvol = bat["cellVoltage"]
    if "cellVoltageLowV" in bvol:
        flat["batVcl"] = bvol["cellVoltageLowV"]
    if "cellVoltageHighV" in bvol:
        flat["batVch"] = bvol["cellVoltageHighV"]


def _flatten_dc_bus_section(device: dict, flat: dict) -> None:
    """vbus."""
    if "dcBus" not in device or not isinstance(device["dcBus"], dict):
        return
    dbus = device["dcBus"]
    if "vbus" in dbus:
        flat["vbus"] = dbus["vbus"]


def _flatten_temperatures_section(device: dict, flat: dict) -> None:
    """tinv."""
    if "temperatures" not in device or not isinstance(device["temperatures"], dict):
        return
    temps = device["temperatures"]
    if "inverterTempC" in temps:
        flat["tinv"] = temps["inverterTempC"]


def _flatten_phase(phi: dict, i: int, flat: dict) -> None:
    """voltageV/currentA/powerW/epsPowerW for one ph1..ph3 phase."""
    if "voltageV" in phi:
        flat[f"ph{i}v"] = phi["voltageV"]
    if "currentA" in phi:
        flat[f"ph{i}i"] = phi["currentA"]
    if "powerW" in phi:
        flat[f"ph{i}p"] = phi["powerW"]
    if "epsPowerW" in phi:
        flat[f"ph{i}Loadp"] = phi["epsPowerW"]


def _flatten_phases_section(device: dict, flat: dict) -> None:
    """Per-phase ph1v/ph1i/ph1p/ph1Loadp .. ph3v/ph3i/ph3p/ph3Loadp."""
    if "phases" not in device or not isinstance(device["phases"], dict):
        return
    phs = device["phases"]
    for i in range(1, 4):
        ph_key = f"ph{i}"
        if ph_key in phs and isinstance(phs[ph_key], dict):
            _flatten_phase(phs[ph_key], i, flat)


def _flatten_grid_section(device: dict, flat: dict) -> None:
    """gridP (W -> kW), gridF, gridPfd, totalEnt, totalEpt."""
    if "grid" not in device or not isinstance(device["grid"], dict):
        return
    grd = device["grid"]
    if "powerW" in grd and grd["powerW"] is not None:
        try:
            flat["gridP"] = float(grd["powerW"]) / 1000.0
        except ValueError, TypeError:
            flat["gridP"] = grd["powerW"]
    if "frequencyHz" in grd:
        flat["gridF"] = grd["frequencyHz"]
    if "powerFactor" in grd:
        flat["gridPfd"] = grd["powerFactor"]
    if "energyInKwh" in grd:
        flat["totalEnt"] = grd["energyInKwh"]
    if "energyOutKwh" in grd:
        flat["totalEpt"] = grd["energyOutKwh"]


def _copy_remaining_root_keys(device: dict, flat: dict) -> None:
    """Copy any other keys at the root that aren't dictionaries."""
    for k, v in device.items():
        if k not in flat and not isinstance(v, dict):
            mapped_k = _PUSH_KEY_MAP.get(k, k)
            flat[mapped_k] = v


# Deployment-configured secret for log masking. If not provided,
# falls back to a process-random secret.
_LOG_SALT = os.environ.get("HYXI_LOG_SALT", "").encode("utf-8") or secrets.token_bytes(
    16
)


def set_log_salt(salt: str | bytes) -> None:
    """Set a deployment-stable secret for cross-device log correlation."""
    global _LOG_SALT  # pylint: disable=global-statement
    if isinstance(salt, str):
        salt = salt.encode("utf-8")
    _LOG_SALT = salt
    _mask_id.cache_clear()


@functools.lru_cache(maxsize=1024)
def _mask_id(value: str) -> str:
    """Mask an identifier (SN, plant ID, etc.) for logs.

    Returns the first 8 hex characters of a salted HMAC-SHA256 digest of
    `value` (e.g. a 14-digit serial becomes an 8-char token) -- stable
    within a run so the same identifier correlates across log lines,
    without exposing the original value or its length. The salt is
    per-process (or `HYXI_LOG_SALT` when set), so the mapping is not
    reproducible across runs.
    """
    if not value or value == "None":
        return "****"
    id_str = str(value)
    return hmac.new(_LOG_SALT, id_str.encode("utf-8"), hashlib.sha256).hexdigest()[:8]


# Keys in raw API response dicts that contain identifying or personal information.
_SENSITIVE_KEYS = frozenset(
    {
        "deviceSn",
        "parentSn",
        "batSn",
        "emsSn",
        "alias",
        "plantId",
        "gprsImei",
        "plantAddress",  # Full home/site address — hard-redact
        "plantName",
        "deviceName",
        "alarmName",
        "token",
        "access_token",
        "refresh_token",
        "password",
    }
)


def _sanitize_dict(raw: dict) -> dict[str, Any]:
    """Return a copy of a raw API response dict with sensitive fields masked.

    Used before logging raw API payloads so that SNs, plant IDs, and personal
    details (e.g. home address) are never written to the log in plain text.
    """
    result: dict[str, Any] = {}
    for k, v in raw.items():
        if k == "plantAddress":
            result[k] = "[REDACTED]"
        elif k in _SENSITIVE_KEYS and v:
            result[k] = _mask_id(str(v))
        elif isinstance(v, dict):
            result[k] = _sanitize_dict(v)
        elif isinstance(v, list):
            result[k] = _sanitize_list(v)
        else:
            result[k] = v
    return result


def _sanitize_list(raw_list: list) -> list[Any]:
    """Recursively sanitize items in a list, converting empty strings to None."""
    result: list[Any] = []
    for item in raw_list:
        if isinstance(item, dict):
            result.append(_sanitize_dict(item))
        elif isinstance(item, list):
            result.append(_sanitize_list(item))
        elif item == "":
            result.append(None)
        else:
            result.append(item)
    return result


def _sanitize_response_error(
    e: aiohttp.ClientResponseError,
) -> aiohttp.ClientResponseError:
    """Return a copy of a ClientResponseError with the query string stripped
    from its URL.

    aiohttp embeds the full request URL, including query params, in the
    exception's own string representation -- for this API, that means
    deviceSn/plantId would otherwise reach the log in plain text (bypassing
    _mask_id) any time an HTTP call fails and the exception gets logged.
    """
    sanitized_url = e.request_info.real_url.with_query(None)
    sanitized_request_info = e.request_info._replace(
        url=sanitized_url, real_url=sanitized_url
    )
    return aiohttp.ClientResponseError(
        sanitized_request_info,
        e.history,
        status=e.status,
        message=getattr(e, "message", ""),
        headers=getattr(e, "headers", None),
    )


# Per-poll fetch kinds, for throttling repeated failure logs.
_FETCH_METRICS = "metrics"
_FETCH_DEVICE_INFO = "device info"
_FETCH_ALARMS = "alarms"

_PEAK_SHAVING_VALUES = {
    "close": "0",
    "charge": "1",
    "discharge": "2",
    "stop": "3",
    "hold": "4",
}


class HyxiApiClient:  # pylint: disable=too-many-instance-attributes,too-many-public-methods
    """Client for interacting with the HYXI Cloud API."""

    DEFAULT_BASE_URL = "https://open.hyxicloud.com"

    # ── VPP Awareness ────────────────────────────────────────────────────
    # workMode values that indicate an active VPP program is controlling
    # this device. The 'workMode' field is already returned in regular
    # polling metrics — no separate API call is needed.
    #
    # Confirmed values (live observation + HYXI community research):
    #   "13" = VPP Charge (remote grid charge active)
    #   "14" = VPP Discharge (remote grid discharge active)
    #   "16" = VPP Enrolled / Standby (device registered, NOT under active dispatch)
    #
    # Standard non-VPP modes for reference (NOT included here):
    #   "0" = Self-use / general
    #   "1" = Backup priority
    #   "2" = Time-of-use / peak shaving
    #   "3" = Feed-in priority
    #
    # workMode is returned as a string or integer from the API, cast to string for matching.
    # Source: live workMode value observed during active VPP dispatch,
    # corroborated by HYXI community register documentation.
    VPP_ACTIVE_MODES: frozenset[str] = frozenset(
        {"13", "14"}
    )  # "16" = standby only, not active dispatch

    class ControlError(Exception):
        """Raised when a device control command fails."""

    class ControlNotForwardedError(ControlError):
        """Raised when HYXI accepts a control command but does not forward it
        to the device, because the credentials lack the authorization the
        command needs (VPP control commands need VPP authorization).
        response holds HYXI's answer, including its requestId."""

        def __init__(self, message: str, response: dict) -> None:
            super().__init__(message)
            self.response = response

    class SubscriptionError(Exception):
        """Raised when a subscription request fails."""

    def __init__(
        self,
        access_key,
        secret_key,
        base_url,
        session: aiohttp.ClientSession,
        max_concurrent_requests: int = 5,
    ):
        self.access_key = access_key
        self.secret_key = secret_key
        self._secret_key_bytes = secret_key.encode("utf-8")
        self.base_url = base_url.rstrip("/")
        self.session = session
        self.token: str | None = None
        self.token_expires_at: float = 0.0
        # Reported with each token.
        self.authorization_type: AuthorizationType | None = None
        self._token_refresh: asyncio.Task | None = None
        if max_concurrent_requests < 1:
            raise ValueError("max_concurrent_requests must be at least 1")
        self._request_semaphore = asyncio.Semaphore(max_concurrent_requests)
        # Cause of the last failure per (fetch kind, SN or plant ID).
        self._failing_fetches: dict[tuple[str, str], str] = {}

        # Structural & Metadata Cache
        self._discovery_cache: dict[str, Any] = {
            "plants": None,  # list[dict] | None
            "device_info": {},  # SN -> dict (static data)
        }
        self._discovery_cache_expires_at: float = 0.0
        self._discovery_cache_ttl = 3600  # 1 hour default
        self._incomplete_discovery_retry = INCOMPLETE_DISCOVERY_RETRY

    def _log_fetch_failure(
        self, kind: str, subject_id: str, msg: str, detail: Any, *, error: bool = False
    ) -> None:
        """Log a failed per-poll fetch in full the first time each cause
        occurs -- ERROR with traceback for an unexpected exception (detail is
        the exception), WARNING for an API rejection (detail is the sanitized
        response) -- then at DEBUG while the same cause repeats.

        The cause is the exception type or the rejection code. msg takes two
        arguments: the masked subject_id (SN or plant ID) and detail.

        Within a poll, a fetch nothing answered is held back until the poll
        ends.
        """
        reach = _poll_reach.get()
        if reach and error and isinstance(detail, _UNREACHABLE_ERRORS):
            reach.unanswered.append((kind, subject_id, msg, detail))
            return
        if error:
            cause = f"error:{type(detail).__name__}"
        else:
            cause = f"rejected:{detail.get('code')}"
        key = (kind, subject_id)
        if self._failing_fetches.get(key) == cause:
            _LOGGER.debug(msg, _mask_id(subject_id), detail)
            return
        self._failing_fetches[key] = cause
        if error:
            _LOGGER.error(msg, _mask_id(subject_id), detail, exc_info=detail)
        else:
            _LOGGER.warning(msg, _mask_id(subject_id), detail)

    def _log_fetch_recovered(self, kind: str, subject_id: str) -> None:
        """Log once when a per-poll fetch that was failing succeeds again."""
        if self._failing_fetches.pop((kind, subject_id), None):
            _LOGGER.info("HYXI %s fetch for %s recovered", kind, _mask_id(subject_id))

    def _device_info_cache(self) -> dict | None:
        """The per-device discovery cache, or None if it is not a dict."""
        info_cache = self._discovery_cache.get("device_info")
        return info_cache if isinstance(info_cache, dict) else None

    def _update_discovery_cache(self, sn: str, entry: dict) -> dict | None:
        """Update the discovery cache with basic entry structure, returning
        the device's cache record."""
        info_cache = self._device_info_cache()
        if info_cache is None:
            return None
        cached = info_cache.setdefault(sn, {})
        device_type = entry.get("device_type_code", "Unknown")
        if cached.get("device_type_code") != device_type:
            for key in _DEVICE_INFO_CACHE_KEYS:
                cached.pop(key, None)
        cached.update(
            {
                "model": entry.get("model", "Unknown"),
                "device_type_code": device_type,
                "device_name": entry.get("device_name"),
                "sw_version": entry.get("sw_version"),
                "hw_version": entry.get("hw_version"),
            }
        )
        return cached

    def _generate_headers(self, path, method, is_token_request=False):
        """Generates headers matching HYXI's official Java SDK implementation."""
        now_ms = int(time.time() * 1000)
        timestamp = str(now_ms)

        # 🚀 Generate a truly unique Nonce for concurrent requests
        nonce = os.urandom(4).hex()

        hex_hash = _GRANT_TYPE_HASH if is_token_request else _EMPTY_STR_HASH
        string_to_sign = f"{path}\n{method.upper()}\n{hex_hash}\n"

        # 🚀 Do not poison the signature with an expired token!
        token_str = "" if is_token_request else (self.token or "")

        # Build the final string
        sign_string = f"{self.access_key}{token_str}{timestamp}{nonce}{string_to_sign}"
        hmac_bytes = hmac.new(
            self._secret_key_bytes, sign_string.encode("utf-8"), hashlib.sha512
        ).digest()
        signature = base64.b64encode(hmac_bytes).decode("utf-8")

        headers = {
            "accessKey": self.access_key,
            "timestamp": timestamp,
            "nonce": nonce,
            "sign": signature,
            "Content-Type": "application/json",
        }

        if is_token_request:
            headers["sign-headers"] = "grantType"
        elif token_str:
            headers["Authorization"] = token_str

        return headers

    async def _request(
        self, method: str, path: str, is_token_request: bool = False, **kwargs
    ) -> tuple[int, dict]:
        """Centralized helper for making HTTP requests."""
        url = f"{self.base_url}{path}"

        kwargs.setdefault("timeout", 15)

        if method.upper() not in ("GET", "POST"):
            raise ValueError(f"Unsupported HTTP method: {method}")

        _LOGGER.debug("HYXI %s %s", method.upper(), path)

        request_func = getattr(self.session, method.lower())
        had_token = self.token is not None
        # Token requests skip the concurrency limit so a refresh never queues
        # behind data requests; headers are signed once a slot is free, so a
        # queued request carries a current timestamp and token.
        limiter = (
            contextlib.nullcontext() if is_token_request else self._request_semaphore
        )
        async with limiter:
            if not is_token_request and had_token and self.token is None:
                # Rejected by the server while this request was queued; sending
                # it now would go out without any token.
                raise TokenRejectedError("Token rejected while request was queued")
            headers = self._generate_headers(
                path, method.upper(), is_token_request=is_token_request
            )
            signed_token = headers.get("Authorization")
            async with request_func(url, headers=headers, **kwargs) as response:
                if reach := _poll_reach.get():
                    reach.answered = True
                status = response.status

                if is_token_request and status in (401, 403):
                    return status, {}

                try:
                    response.raise_for_status()
                except aiohttp.ClientResponseError as e:
                    raise _sanitize_response_error(e) from None
                try:
                    res = await response.json()
                except ValueError as e:
                    raise aiohttp.ClientPayloadError("response body is not JSON") from e
                if not isinstance(res, dict):
                    raise aiohttp.ClientPayloadError(
                        "response body is not a JSON object"
                    )

                _LOGGER.debug(
                    "HYXI %s %s -> status=%s success=%s",
                    method.upper(),
                    path,
                    status,
                    res.get("success"),
                )

                if not is_token_request and not res.get("success") and res.get("code"):
                    api_code = res.get("code")
                    if api_code in _TOKEN_REJECTION_CODES:
                        _LOGGER.debug(
                            "HYXI Server rejected our token (%s). Forcing immediate token refresh...",
                            api_code,
                        )
                        # Keep a token another caller refreshed meanwhile.
                        if self.token == signed_token:
                            self.token = None
                            self.token_expires_at = 0
                        raise TokenRejectedError("Server rejected token")

                return status, res

    def _apply_token_response(self, data: dict) -> bool:
        """Parse token and expiration from API response and update state."""
        token_val = data.get("token") or data.get("access_token")

        if not token_val:
            _LOGGER.warning(
                "HYXI token response missing 'token'/'access_token' field: %s",
                _sanitize_dict(data),
            )
            return False

        self.token = str(f"Bearer {token_val}")
        self.token_expires_at = self._calculate_token_expiration(data)
        self.authorization_type = _authorization_type(data.get("authorizationType"))

        return True

    def _calculate_token_expiration(self, data: dict) -> float:
        """Calculate token expiration timestamp from API response."""
        # 1. Grab the raw expiration value exactly as the API sent it
        raw_expires_in = data.get("expiresIn", data.get("expires_in"))
        _LOGGER.debug(
            "HYXI API returned raw token expiration: %s seconds",
            raw_expires_in,
        )

        try:
            lifetime = float(raw_expires_in or 0)
        except TypeError, ValueError:
            lifetime = 0.0
        # Also rejects nan and inf, which fail both comparisons.
        if not 0 < lifetime <= _MAX_TOKEN_LIFETIME:
            if raw_expires_in is not None:
                _LOGGER.warning(
                    "HYXI token expiration %r is not a usable lifetime; "
                    "assuming %d seconds",
                    raw_expires_in,
                    _DEFAULT_TOKEN_LIFETIME,
                )
            lifetime = _DEFAULT_TOKEN_LIFETIME
        # Refresh ahead of expiry, or halfway through a short-lived token.
        refresh_in = max(lifetime - _TOKEN_REFRESH_BUFFER, lifetime / 2)
        token_expires_at = time.time() + refresh_in

        # 4. Log the actual scheduled refresh time
        refresh_time_str = datetime.fromtimestamp(token_expires_at).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        _LOGGER.debug(
            "HYXI Token proactive refresh scheduled in %s seconds (at %s)",
            int(refresh_in),
            refresh_time_str,
        )
        return token_expires_at

    @warnings.deprecated(
        "HyxiApiClient._refresh_token() is deprecated; call ensure_token(), "
        "which raises HyxiAuthError or TokenRequestError on failure"
    )
    async def _refresh_token(self) -> bool | str | None:
        """Status-returning wrapper around ensure_token(), for callers that
        predate its exceptions: True on success, "auth_failed" for rejected
        credentials, None for a network failure, False otherwise."""
        try:
            await self.ensure_token()
        except HyxiAuthError:
            return "auth_failed"
        except TokenNetworkError:
            return None
        except TokenRequestError:
            return False
        return True

    async def ensure_token(self) -> None:
        """Ensure a valid API token, requesting a new one if needed.

        Raises:
            HyxiAuthError: the access/secret key was rejected.
            TokenRequestError: no token could be obtained for any other reason.
        """
        if self._has_valid_token():
            return
        # Concurrent callers share one in-flight request and its outcome.
        # asyncio.wait leaves the shared task running if this caller is
        # cancelled, so one cancellation does not cancel it for all.
        if self._token_refresh is None or self._token_refresh.done():
            self._token_refresh = asyncio.create_task(self._request_token())
            self._token_refresh.add_done_callback(_mark_exception_retrieved)
        refresh = self._token_refresh
        await asyncio.wait([refresh])
        refresh.result()

    def _has_valid_token(self) -> bool:
        return bool(self.token) and time.time() < self.token_expires_at

    async def _request_token(self) -> None:
        """Fetch a token and store it on the client; ensure_token documents
        the errors raised."""
        path = "/api/authorization/v1/token"

        try:
            status, res = await self._request(
                "POST", path, is_token_request=True, json={"grantType": 1}
            )
        except (aiohttp.ClientError, TimeoutError) as e:
            # Only transport-layer errors are relabeled here -- anything else
            # (e.g. a parsing bug) is a real bug and should surface as one,
            # not get silently reported as "the network is flaky" forever.
            _LOGGER.debug("HYXI Token Request Failed (network/connection error): %s", e)
            raise TokenNetworkError(
                f"network or connection error ({type(e).__name__}: {e})"
            ) from e

        if status in (401, 403):
            _LOGGER.error("HYXI API: Token request unauthorized (401/403)")
            raise HyxiAuthError(f"token request unauthorized, HTTP {status}")

        if not res.get("success"):
            _LOGGER.error("HYXI API Token Rejected: %s", _sanitize_dict(res))
            code = res.get("code")
            if str(code) in _CREDENTIAL_REJECTION_CODES:
                raise HyxiAuthError(f"token request rejected, code {code}")
            raise TokenRequestError(f"token request rejected, code {code}")

        data = res.get("data")
        if not isinstance(data, dict) or not self._apply_token_response(data):
            raise TokenRequestError("token response missing token")
        _LOGGER.debug("HYXI token refresh succeeded")

    async def _ensure_authenticated(self, error_cls: type[Exception]) -> None:
        """Refresh the API token or raise the provided domain error."""
        try:
            await self.ensure_token()
        except HyxiAuthError as err:
            raise error_cls("Authentication failed") from err
        except TokenRequestError as err:
            raise error_cls(f"Could not obtain API token: {err}") from err

    async def _execute_with_auth_retry(
        self, method: str, path: str, error_cls: type[Exception], **kwargs
    ) -> dict:
        """Execute a request with automatic re-authentication if the token is rejected."""
        _, res = await self._with_token_retry(
            lambda: self._request(method, path, **kwargs),
            path,
            authenticate=lambda: self._ensure_authenticated(error_cls),
        )

        if res is None or not res.get("success"):
            code = res.get("code", "unknown") if res else "no_response"
            msg = res.get("msg", "") if res else ""
            raise error_cls(f"request failed (code={code}): {msg}")

        return res

    async def _fetch_device_metrics(self, sn, entry):
        """Helper to fetch detailed metrics for a single device."""
        q_path = "/api/device/v2/queryDeviceData"
        _LOGGER.debug("HYXI fetching device metrics for %s", _mask_id(sn))
        try:
            _, res_q = await self._request("GET", q_path, params={"deviceSn": sn})

            if res_q.get("success"):
                data_list = res_q.get("data", [])
                m_raw = _parse_data_list(data_list)
                device_type = entry.get("device_type_code", "")
                _normalize_raw_metrics(m_raw, device_type)

                # 🚀 Sanitization: If this is a Collector, ignore battery/power metrics that shouldn't be here.
                # This prevents "Collector" entities in Home Assistant from showing ghost battery stats.
                if device_type == "COLLECTOR":
                    entry["metrics"].update(_filter_collector_metrics(m_raw))
                else:
                    entry["metrics"].update(m_raw)

                if (
                    "gridP" in m_raw
                    or "pbat" in m_raw
                    or "batP" in m_raw
                    or "pvPower" in m_raw
                    or "gridF" in m_raw
                ):
                    entry["metrics"].update(
                        _compute_derived_metrics(m_raw, device_type)
                    )
                self._log_fetch_recovered(_FETCH_METRICS, sn)
            else:
                self._log_fetch_failure(
                    _FETCH_METRICS,
                    sn,
                    "HYXI API metrics rejected for %s: %s",
                    _sanitize_dict(res_q),
                )
        except TokenRejectedError:  # pylint: disable=try-except-raise
            raise
        except Exception as e:
            self._log_fetch_failure(
                _FETCH_METRICS, sn, "Error fetching metrics for %s: %s", e, error=True
            )

    async def query_ems_basic_details(self, ems_sn):
        """Acquire basic data for Energy Storage Systems (ESS)."""
        path = "/api/ems/v1/queryBasicDetails"
        _LOGGER.debug("HYXI fetching EMS basic details for %s", _mask_id(ems_sn))
        try:
            _, res = await self._request("GET", path, params={"emsSn": ems_sn})

            if res.get("code") == "0":
                data = res.get("data", [])
                return _parse_ems_kv(data)

            _LOGGER.warning(
                "HYXI EMS Basic Data Request Rejected for %s: %s",
                _mask_id(ems_sn),
                _sanitize_dict(res),
            )
        except TokenRejectedError:  # pylint: disable=try-except-raise
            raise
        except Exception as e:
            _LOGGER.exception(
                "HYXI EMS Basic Data Request Failed for %s: %s", _mask_id(ems_sn), e
            )
        return {}

    @staticmethod
    def _extract_battery_info(i_raw):
        """Helper to extract battery-specific device info."""
        return {
            "batCap": _get_f("batCap", i_raw),
            "packNum": int(i_raw.get("packNum") or 1),
            "maxChargePower": _get_f("maxChargePower", i_raw)
            or _get_f("maxChargingDischargingPower", i_raw),
            "maxDischargePower": _get_f("maxDischargePower", i_raw)
            or _get_f("maxChargingDischargingPower", i_raw),
        }

    @staticmethod
    def _extract_device_info_metadata(entry, i_raw):
        """Helper to extract metadata from device info."""
        sw_ver = i_raw.get("swVerSys") or i_raw.get("swVerMaster") or i_raw.get("swVer")
        hw_ver = i_raw.get("hwVer")
        if sw_ver:
            entry["sw_version"] = sw_ver
        if hw_ver:
            entry["hw_version"] = hw_ver

        detailed_model = i_raw.get("model")
        if detailed_model and detailed_model != entry.get("model"):
            entry["model"] = detailed_model

        base_info = {
            "hw_version": hw_ver,
            "_sw_ver_sys": sw_ver,
            "signalIntensity": i_raw.get("signalIntensity"),
            "signalVal": i_raw.get("signalVal"),
            "wifiVer": i_raw.get("wifiVer") or i_raw.get("swVerWifi"),
            "comMode": i_raw.get("comMode"),
            "swVerMaster": i_raw.get("swVerMaster"),
            "swVerSlave": i_raw.get("swVerSlave"),
            "ratedFrequency": i_raw.get("ratedFrequency"),
        }

        device_type_code = entry.get("device_type_code", "")
        if device_type_code in _battery_device_types:
            base_info.update(HyxiApiClient._extract_battery_info(i_raw))

        entry["metrics"].update(base_info)
        return base_info

    async def _fetch_device_info(self, sn, entry):
        """Helper to fetch static device info (firmware, capacity, limits)."""
        i_path = "/api/device/v1/queryDeviceInfo"
        _LOGGER.debug("HYXI fetching device info for %s", _mask_id(sn))
        try:
            _, res_i = await self._request("GET", i_path, params={"deviceSn": sn})

            if res_i.get("success"):
                data_raw = res_i.get("data")
                if isinstance(data_raw, dict):
                    i_raw = data_raw
                elif isinstance(data_raw, list):
                    i_raw = _parse_data_list(data_raw)
                else:
                    i_raw = {}

                base_info = HyxiApiClient._extract_device_info_metadata(entry, i_raw)
                # Only a device discovery creates cache records, so a poll never
                # brings back a device that discovery has just pruned.
                cached = (self._device_info_cache() or {}).get(sn)
                if cached is not None:
                    if i_raw.get("model"):
                        cached["detailed_model"] = i_raw["model"]
                    if base_info["_sw_ver_sys"]:
                        cached["info_sw_version"] = base_info["_sw_ver_sys"]
                    if base_info["hw_version"]:
                        cached["info_hw_version"] = base_info["hw_version"]
                    if i_raw and _is_static_device_info(
                        entry.get("device_type_code", ""), base_info
                    ):
                        cached["info_metrics"] = base_info
                    else:
                        cached.pop("info_metrics", None)
                self._log_fetch_recovered(_FETCH_DEVICE_INFO, sn)
            else:
                self._log_fetch_failure(
                    _FETCH_DEVICE_INFO,
                    sn,
                    "HYXI INFO API Rejected for %s: %s",
                    _sanitize_dict(res_i),
                )

        except TokenRejectedError:  # pylint: disable=try-except-raise
            raise
        except Exception as e:
            self._log_fetch_failure(
                _FETCH_DEVICE_INFO,
                sn,
                "Error fetching device info for %s: %s",
                e,
                error=True,
            )

    async def _fetch_all_for_device(self, sn, entry, dev_type, fetch_info=True):
        """Fetch device info and telemetry concurrently, merging the results.

        Every non-communication-unit device, Micro ESS/Halo included, sources
        its telemetry from ``_fetch_device_metrics``
        (``/api/device/v2/queryDeviceData``). ``fetch_info=False`` skips the
        static device info, for a device whose info is already in ``entry``.
        """
        fetches = []
        if fetch_info:
            fetches.append(self._fetch_device_info(sn, entry))
        if dev_type not in _COMM_UNIT_DEVICE_TYPES:
            fetches.append(self._fetch_device_metrics(sn, entry))
        await _gather(*fetches)

        return sn, entry

    async def _fetch_all_pages(
        self, path: str, body: dict, list_key: str, page_size: int
    ) -> tuple[dict, list]:
        """POST a paged list request and follow its totalPage.

        Returns the last response and the items from every page. On the first
        page, data that is a plain list is taken as the whole list, and data
        that is missing or has no list key as an empty one. A rejected page, a
        page whose list is not a list, a later page without its list, or more
        pages than _MAX_LIST_PAGES gives a failed response and no items, so a
        partial list is never taken for the full one.
        """
        items: list = []
        for page in range(1, _MAX_LIST_PAGES + 1):
            _, res = await self._request(
                "POST", path, json={**body, "pageSize": page_size, "currentPage": page}
            )
            if not res.get("success"):
                return res, []
            data: Any = res.get("data")
            if page == 1 and not isinstance(data, dict):
                return res, data if isinstance(data, list) else []
            page_items = _page_items(data, list_key, page)
            if page_items is None:
                return _paging_failure(f"page {page} has no {list_key} list"), []
            items.extend(page_items)
            if page >= _total_pages(data):
                return res, items
        return _paging_failure(f"more than {_MAX_LIST_PAGES} pages"), []

    async def _fetch_device_list_for_plant(self, plant_id: str) -> list[dict] | None:
        """Fetch the raw device list from the API for a specific plant."""
        d_path = "/api/plant/v1/devicePage"
        res_d, devices = await self._fetch_all_pages(
            d_path, {"plantId": plant_id}, "deviceList", 50
        )

        if not res_d.get("success"):
            _LOGGER.error(
                "HYXI API Device Fetch Rejected for Plant %s: %s",
                _mask_id(plant_id),
                _sanitize_dict(res_d),
            )
            return None

        if _LOGGER.isEnabledFor(logging.DEBUG):
            _LOGGER.debug(
                "HYXI Discovered Devices for Plant %s: [%s]",
                _mask_id(plant_id),
                ", ".join(_mask_id(d.get("deviceSn", "UNKNOWN")) for d in devices),
            )
        return devices

    async def _fetch_devices_for_plant(self, plant_id, state: FetchState):
        """Helper to fetch devices for a single plant concurrently."""
        try:
            devices = await self._fetch_device_list_for_plant(plant_id)
            if devices is None:
                state.discovery_incomplete = True
                return

            await self._process_devices_for_plant(devices, state)

        except TokenRejectedError:  # pylint: disable=try-except-raise
            raise
        except Exception as e:
            state.discovery_incomplete = True
            _LOGGER.exception(
                "Error fetching devices for plant %s: %s", _mask_id(plant_id), e
            )

    async def _process_devices_for_plant(self, devices: list[dict], state: FetchState):
        """Helper to process a list of devices, extracting metrics and sub-devices."""
        sub_device_tasks = []
        for d in devices:
            sn = d.get("deviceSn")
            if not sn:
                continue

            state.discovered_sns.add(sn)
            entry, dev_type = HyxiApiClient._build_device_entry(sn, d, state.now)

            HyxiApiClient._apply_cached_device_info(
                entry, self._update_discovery_cache(sn, entry)
            )

            state.metric_tasks.append((sn, entry, dev_type))

            # 🚀 DEEP DISCOVERY: If this is a Collector, DMU, or Inverter, find its children!
            if dev_type in _parent_device_types:
                _LOGGER.debug(
                    "HYXI Parent Device Found: %s (%s). Probing for sub-devices...",
                    _mask_id(sn),
                    dev_type,
                )
                sub_device_tasks.append(self._fetch_sub_devices(sn, state))

        if sub_device_tasks:
            await _gather(*sub_device_tasks)

    async def _fetch_sub_device_list(self, parent_sn: str) -> list[dict] | None:
        """Fetch the list of sub-devices from the API, or None if the request
        was rejected or failed."""
        sd_path = "/api/device/v1/getSubDevicePage"
        _LOGGER.debug("HYXI fetching sub-device list for %s", _mask_id(parent_sn))
        try:
            res_sd, children = await self._fetch_all_pages(
                sd_path, {"parentSn": parent_sn}, "childDevice", 50
            )

            if not res_sd.get("success"):
                _LOGGER.error(
                    "HYXI API Sub-Device Fetch Rejected for %s: %s",
                    _mask_id(parent_sn),
                    _sanitize_dict(res_sd),
                )
                return None

            return children
        except TokenRejectedError:  # pylint: disable=try-except-raise
            raise
        except Exception as e:
            _LOGGER.exception(
                "Error fetching sub-device list for %s: %s", _mask_id(parent_sn), e
            )
            return None

    async def _fetch_sub_devices(self, parent_sn, state: FetchState):
        """Fetch sub-devices under a communication unit (Collector/DMU)."""
        try:
            children = await self._fetch_sub_device_list(parent_sn)
            if children is None:
                state.discovery_incomplete = True
                return
            if not children:
                return

            if _LOGGER.isEnabledFor(logging.DEBUG):
                _LOGGER.debug(
                    "HYXI Found %s sub-devices under %s: [%s]",
                    len(children),
                    _mask_id(parent_sn),
                    ", ".join(_mask_id(c.get("deviceSn", "UNKNOWN")) for c in children),
                )

            for c in children:
                sn = c.get("deviceSn")
                if not sn or sn in state.discovered_sns:
                    continue

                state.discovered_sns.add(sn)
                entry, raw_type = HyxiApiClient._build_device_entry(sn, c, state.now)

                HyxiApiClient._apply_cached_device_info(
                    entry, self._update_discovery_cache(sn, entry)
                )

                # These are real devices, so store args for later metric/info fetch
                state.metric_tasks.append((sn, entry, raw_type))

        except TokenRejectedError:  # pylint: disable=try-except-raise
            raise
        except Exception as e:
            state.discovery_incomplete = True
            _LOGGER.exception(
                "Error fetching sub-devices for %s: %s", _mask_id(parent_sn), e
            )

    async def _fetch_alarms_for_plant(self, plant_id):
        """Helper to fetch active alarms for a single plant."""
        a_path = "/api/alarm/v1/plantAlarmPage"
        _LOGGER.debug("HYXI fetching alarms for plant %s", _mask_id(plant_id))
        try:
            res_a, alarms = await self._fetch_all_pages(
                a_path, {"plantId": plant_id}, "pageData", 100
            )

            if not res_a.get("success"):
                self._log_fetch_failure(
                    _FETCH_ALARMS,
                    plant_id,
                    "HYXI API Alarm Fetch Rejected for Plant %s: %s",
                    _sanitize_dict(res_a),
                )
                return []

            # Enrichment: Map raw alarmCodes to official descriptions
            for a in alarms:
                code = str(a.get("alarmCode", ""))
                if alarm_name := ALARM_CODE_MAP.get(code):
                    a["alarmName"] = alarm_name

            self._log_fetch_recovered(_FETCH_ALARMS, plant_id)
            return alarms
        except TokenRejectedError:  # pylint: disable=try-except-raise  # pylint: disable=try-except-raise
            raise
        except Exception as e:
            self._log_fetch_failure(
                _FETCH_ALARMS,
                plant_id,
                "Error fetching alarms for plant %s: %s",
                e,
                error=True,
            )
            return []

    async def get_all_device_data(
        self, allow_back_discovery: bool = False, force_discovery: bool = False
    ):
        """Fetches data with built-in retry logic and returns attempt count.

        Returns None once every retry has failed for a transient reason.

        Raises:
            HyxiAuthError: the access/secret key was rejected. Not retried --
                retrying cannot fix bad credentials.
        """

        for attempt in range(1, MAX_RETRIES + 1):
            err: aiohttp.ClientError | TimeoutError | None = None
            try:
                cycle_start = time.time()
                data = await self._execute_fetch_all(
                    allow_back_discovery=allow_back_discovery,
                    force_discovery=force_discovery,
                )
                if data is not None:
                    # ✅ Success
                    _LOGGER.debug(
                        "HYXI fetch cycle complete: %d devices in %.2fs (attempt %s/%s)",
                        len(data),
                        time.time() - cycle_start,
                        attempt,
                        MAX_RETRIES,
                    )
                    return {"data": data, "attempts": attempt}

                # If we get here, data was None (soft failure). Trigger a retry manually.
                err = aiohttp.ClientError("Fetch returned None, triggering retry.")

            except (aiohttp.ClientError, TimeoutError) as e:
                err = e

            # Every path that reaches here has either returned already
            # (success), raised (HyxiAuthError), or set `err` above -- the false side
            # is unreachable given the current control flow, kept as a guard
            # against future refactors rather than something a test can
            # exercise honestly today.
            if err is not None:  # pragma: no branch
                if attempt < MAX_RETRIES:
                    wait_time = attempt * RETRY_DELAY
                    _LOGGER.debug(
                        "HYXI Connection attempt %s/%s failed. Retrying in %ss... (Error: %s)",
                        attempt,
                        MAX_RETRIES,
                        wait_time,
                        err,
                    )
                    await asyncio.sleep(wait_time)
                else:
                    _LOGGER.error(
                        "HYXI Cloud connection failed after %s attempts: %s",
                        MAX_RETRIES,
                        err,
                    )

        return None

    async def _fetch_plants(self):
        """Helper to fetch plants associated with the account."""
        p_path = "/api/plant/v1/page"
        res_p, plants = await self._fetch_all_pages(p_path, {}, "list", 10)

        if not res_p.get("success"):
            _LOGGER.error("HYXI API Plant Fetch Rejected: %s", _sanitize_dict(res_p))
            return None

        if not plants:
            _LOGGER.warning(
                "HYXI API: No plants found associated with this account. "
                "If your developer email differs from your app email, you must share "
                "your Plant from the app to the developer email first."
            )
        elif _LOGGER.isEnabledFor(logging.DEBUG):
            _LOGGER.debug(
                "HYXI Discovered Plants: [%s]",
                ", ".join(_mask_id(p.get("plantId", "UNKNOWN")) for p in plants),
            )

        return plants

    def _build_plant_tasks(
        self,
        state: FetchState,
        include_devices: bool = True,
        include_alarms: bool = True,
    ):
        """Extract plant processing loop to synchronously build tasks."""
        device_fetch_tasks = []
        alarm_fetch_tasks = []

        for p in state.plants:
            plant_id = p.get("plantId")
            if not plant_id:
                continue

            if include_devices:
                device_fetch_tasks.append(
                    self._fetch_devices_for_plant(plant_id, state)
                )
            if include_alarms:
                alarm_fetch_tasks.append(self._fetch_alarms_for_plant(plant_id))

        return device_fetch_tasks, alarm_fetch_tasks

    async def _fetch_and_process_alarms(
        self,
        alarm_fetch_tasks,
        state: FetchState,
        allow_back_discovery: bool = False,
    ):
        """Helper to execute alarm tasks and trigger back-discovery processing."""
        if not alarm_fetch_tasks:
            return []

        alarm_results = await _gather(*alarm_fetch_tasks)
        return await self._process_alarms_and_back_discovery(
            alarm_results,
            state,
            allow_back_discovery=allow_back_discovery,
        )

    @staticmethod
    async def _execute_device_tasks(device_fetch_tasks):
        """Helper to conditionally execute device tasks concurrently."""
        if device_fetch_tasks:
            await _gather(*device_fetch_tasks)

    async def _execute_metric_tasks(self, plant_alarms, state: FetchState):
        """Helper to conditionally execute metrics and map alarms."""
        if state.metric_tasks:
            await self._execute_metrics_and_map_alarms(plant_alarms, state)

    def _handle_back_discovery_alarm(
        self, a, plant_id, state: FetchState, sub_device_tasks
    ):
        """Helper to process a single alarm for back-discovery of unlisted devices."""
        sn = a.get("deviceSn")
        # Robustness: Skip null, empty, or dummy SNs (less than 5 chars)
        if not sn or len(str(sn)) < 5 or sn in state.discovered_sns:
            return

        _LOGGER.info(
            "HYXI Back-discovering device %s found in alarms for plant %s...",
            _mask_id(sn),
            _mask_id(plant_id),
        )
        state.discovered_sns.add(sn)

        entry, dev_type = HyxiApiClient._build_device_entry(sn, a, state.now)
        HyxiApiClient._apply_cached_device_info(
            entry, self._update_discovery_cache(sn, entry)
        )
        state.metric_tasks.append((sn, entry, dev_type))

        # 🚀 DEEP BACK-DISCOVERY: If this is a parent, search for ITS children too!
        if dev_type in _parent_device_types:
            sub_device_tasks.append((sn, state))

    async def _process_alarms_and_back_discovery(
        self,
        alarm_results,
        state: FetchState,
        allow_back_discovery: bool = False,
    ):
        """Helper to process alarms and perform back-discovery of unlisted devices."""
        _LOGGER.debug(
            "HYXI Processing alarms (allow_back_discovery=%s)", allow_back_discovery
        )
        plant_alarms = []
        sub_device_tasks: list[asyncio.Task] = []
        for i, alarms in enumerate(alarm_results):
            if not isinstance(alarms, list):
                continue

            plant_alarms.extend(alarms)
            plant_id = state.plants[i].get("plantId")

            # 🚀 Back-Discovery: Check if alarms contain SNs we didn't find in devicePage
            if allow_back_discovery:
                for a in alarms:
                    self._handle_back_discovery_alarm(
                        a, plant_id, state, sub_device_tasks
                    )

        if sub_device_tasks:
            tasks = [self._fetch_sub_devices(sn, s) for sn, s in sub_device_tasks]
            await _gather(*tasks)

        return plant_alarms

    async def _execute_metrics_and_map_alarms(self, plant_alarms, state: FetchState):
        """Helper to execute metric tasks and map alarms to devices."""
        # Precompute alarm mapping to optimize from O(N*M) to O(N+M)
        alarms_by_sn = defaultdict(list)
        for a in plant_alarms:
            sn = a.get("deviceSn")
            if sn:
                alarms_by_sn[sn].append(a)

        # Convert argument tuples to coroutines just in time
        tasks = [
            self._fetch_all_for_device(
                sn, entry, dev_type, fetch_info=sn not in state.cached_info_sns
            )
            for sn, entry, dev_type in state.metric_tasks
        ]

        if tasks:
            updated_entries = await _gather(*tasks)
            for sn, entry in updated_entries:
                if sn:
                    # Map the relevant active alarms to this specific device
                    entry["alarms"] = alarms_by_sn.get(sn, [])
                    state.results[sn] = entry

    async def _execute_fetch_all(
        self, allow_back_discovery: bool = False, force_discovery: bool = False
    ):
        """Rediscover devices if forced or the discovery cache has expired,
        then poll them."""
        return await self._with_token_retry(
            lambda: self._fetch_all_once(allow_back_discovery, force_discovery),
            "the fetch cycle",
        )

    async def _fetch_all_once(
        self, allow_back_discovery: bool, force_discovery: bool
    ) -> dict | None:
        """One discovery-if-due and poll, with the current token."""
        discovery_state = None
        expires_in = self._discovery_cache_expires_at - time.time()
        if force_discovery or expires_in <= 0:
            discovery_state = await self._discover(allow_back_discovery)
        else:
            _LOGGER.debug(
                "HYXI discovery cache valid (expires in %.0fs), polling only",
                expires_in,
            )

        results = await self._poll_inventory(allow_back_discovery)
        if (
            not results
            and discovery_state is not None
            and discovery_state.discovery_incomplete
        ):
            # Nothing known and nothing listed: let the caller's retry run.
            return None
        return results

    def _schedule_next_discovery(self, state: FetchState) -> None:
        """Set when get_all_device_data next rediscovers on its own: after
        the cache lifetime once a discovery is complete, sooner (backing off)
        while it stays incomplete, and on the next attempt if no plant list
        came back."""
        if not state.discovery_incomplete:
            self._discovery_cache_expires_at = time.time() + self._discovery_cache_ttl
            self._incomplete_discovery_retry = INCOMPLETE_DISCOVERY_RETRY
            return
        if not state.plants:
            self._discovery_cache_expires_at = 0
            return
        retry_in = self._incomplete_discovery_retry
        self._discovery_cache_expires_at = time.time() + retry_in
        self._incomplete_discovery_retry = min(retry_in * 2, self._discovery_cache_ttl)
        _LOGGER.debug("HYXI retrying full discovery in %ds", retry_in)

    async def discover_devices(
        self, allow_back_discovery: bool = False
    ) -> DiscoveryResult:
        """Discover the account's plants and devices, and refresh their
        static device info.

        Updates the device inventory that poll_devices() polls. When the plant
        list or some plant's or parent device's list cannot be fetched, the
        discovery is reported as incomplete and previously known devices are
        kept. allow_back_discovery also adds devices that appear only in the
        plants' alarms.

        To detect added or removed devices, compare the serial numbers (the
        keys of DiscoveryResult.devices); the values also carry firmware
        versions, which change on an update.

        Raises:
            HyxiAuthError: the access/secret key was rejected.
            aiohttp.ClientError, TimeoutError: the plant list could not be
                fetched.
        """
        state = await self._with_token_retry(
            lambda: self._discover(allow_back_discovery), "device discovery"
        )
        return DiscoveryResult(
            devices=self._inventory(), complete=not state.discovery_incomplete
        )

    async def _discover(self, allow_back_discovery: bool) -> FetchState:
        """Run a discovery and commit it to the device inventory."""
        state = FetchState(now=datetime.now(UTC).isoformat())
        plants = await self._fetch_plants()
        if plants is None:
            _LOGGER.warning(
                "HYXI plant list could not be fetched; keeping previously known devices"
            )
            state.discovery_incomplete = True
            self._schedule_next_discovery(state)
            return state

        state.plants = plants
        self._discovery_cache["plants"] = plants
        device_fetch_tasks, alarm_fetch_tasks = self._build_plant_tasks(
            state, include_alarms=allow_back_discovery
        )
        await _gather(
            HyxiApiClient._execute_device_tasks(device_fetch_tasks),
            self._fetch_and_process_alarms(
                alarm_fetch_tasks, state, allow_back_discovery=allow_back_discovery
            ),
        )
        # device_info is updated in place: push processing reads device types
        # from it meanwhile.
        await _gather(
            *(self._fetch_device_info(sn, entry) for sn, entry, _ in state.metric_tasks)
        )
        self._commit_discovery(state)
        self._schedule_next_discovery(state)
        return state

    def _commit_discovery(self, state: FetchState) -> None:
        """Prune devices a complete discovery no longer lists; an incomplete
        one keeps every previously known device."""
        if state.discovery_incomplete:
            _LOGGER.warning(
                "HYXI device discovery incomplete: some device lists could not "
                "be fetched, so previously known devices are kept"
            )
            return

        device_info = self._device_info_cache()
        if device_info is not None:
            for sn in device_info.keys() - state.discovered_sns:
                del device_info[sn]
        # Forget failures for devices and plants that are no longer listed.
        listed = state.discovered_sns | {p.get("plantId") for p in state.plants}
        self._failing_fetches = {
            key: cause
            for key, cause in self._failing_fetches.items()
            if key[1] in listed
        }

    def _inventory(self) -> dict[str, dict[str, Any]]:
        """The device inventory as discover_devices() reports it."""
        info_cache = self._device_info_cache() or {}
        return {
            sn: HyxiApiClient._inventory_entry(sn, info)
            for sn, info in info_cache.items()
        }

    async def poll_devices(self) -> dict:
        """Poll metrics and alarms for the devices found by discover_devices(),
        without rediscovering them. Returns {} until a discovery has found
        devices.

        Static device info comes from the inventory. Device info is fetched on
        every poll for devices whose info changes between polls, such as a
        collector reporting its live signal strength, and for devices whose
        info has not been received yet.

        Raises:
            HyxiAuthError: the access/secret key was rejected.
            aiohttp.ClientError, TimeoutError: no token could be obtained, or
                the token was rejected again after re-authenticating.
            aiohttp.ClientConnectionError: no request in the poll got an
                answer from HYXI.
        """
        return await self._with_token_retry(self._poll_reachable, "polling")

    async def _poll_reachable(self) -> dict:
        """One poll of the inventory, raising when HYXI answered none of it."""
        reach = _Reach()
        token = _poll_reach.set(reach)
        try:
            results = await self._poll_inventory(allow_back_discovery=False)
        finally:
            _poll_reach.reset(token)
        unanswered = reach.unanswered
        if unanswered and not reach.answered:
            for _, subject_id, msg, detail in unanswered:
                _LOGGER.debug(msg, _mask_id(subject_id), detail)
            cause = unanswered[-1][3]
            # The raised error is kept by callers; don't keep every failure too.
            unanswered.clear()
            raise aiohttp.ClientConnectionError(
                "HYXI Cloud could not be reached: no request got an answer"
            ) from cause
        for kind, subject_id, msg, detail in unanswered:
            self._log_fetch_failure(kind, subject_id, msg, detail, error=True)
        return results

    async def _with_token_retry[T](
        self,
        operation: Callable[[], Awaitable[T]],
        description: str,
        authenticate: Callable[[], Awaitable[None]] | None = None,
    ) -> T:
        """Run an operation with a valid token, re-authenticating and running
        it once more if the server rejects the token part-way through.
        authenticate obtains the token (default: ensure_token)."""
        authenticate = authenticate or self.ensure_token
        await authenticate()
        try:
            return await operation()
        except TokenRejectedError:
            _LOGGER.debug(
                "HYXI token rejected during %s, re-authenticating and retrying",
                description,
            )
            await authenticate()
            return await operation()

    async def _poll_inventory(self, allow_back_discovery: bool) -> dict:
        """Poll metrics and alarms for the devices in the inventory;
        allow_back_discovery also polls devices that appear only in alarms."""
        state = FetchState(now=datetime.now(UTC).isoformat())
        state.plants = self._discovery_cache.get("plants") or []
        self._queue_cached_devices(state)

        _, alarm_fetch_tasks = self._build_plant_tasks(state, include_devices=False)
        plant_alarms = await self._fetch_and_process_alarms(
            alarm_fetch_tasks,
            state,
            allow_back_discovery=allow_back_discovery,
        )
        await self._execute_metric_tasks(plant_alarms, state)
        return state.results

    def _queue_cached_devices(self, state: FetchState) -> None:
        """Queue metric tasks for the devices in the discovery cache, building
        each entry from its cache record."""
        for sn, info in (self._device_info_cache() or {}).items():
            entry, reusable = HyxiApiClient._cached_device_entry(sn, info, state.now)
            if reusable:
                state.cached_info_sns.add(sn)
            state.metric_tasks.append((sn, entry, entry["device_type_code"]))
            state.discovered_sns.add(sn)

    @staticmethod
    def _inventory_entry(sn: str, info: dict) -> dict[str, Any]:
        """A device's name, model, type and versions from its cache record."""
        return {
            "sn": sn,
            "device_name": info.get("device_name", f"{info['model']} {sn}"),
            "model": info.get("detailed_model") or info["model"],
            "device_type_code": info["device_type_code"],
            "sw_version": info.get("info_sw_version") or info.get("sw_version"),
            "hw_version": info.get("info_hw_version") or info.get("hw_version"),
        }

    @staticmethod
    def _cached_device_entry(sn: str, info: dict, now: str) -> tuple[dict, bool]:
        """Build a device entry from its discovery-cache record, returning it
        and whether its cached device info can stand in for a fresh fetch."""
        entry = {
            **HyxiApiClient._inventory_entry(sn, info),
            "metrics": {"last_seen": now},
        }
        reusable = HyxiApiClient._apply_cached_device_info(entry, info)
        return entry, reusable

    @staticmethod
    def _apply_cached_device_info(entry: dict, cached: dict | None) -> bool:
        """Fill entry with what queryDeviceInfo last reported for the device:
        its detailed model and, for static device info, its info metrics. A
        fresh device-info fetch overwrites these when it succeeds.

        Returns True if the cached info can stand in for a fresh fetch.
        """
        if not cached:
            return False
        entry["model"] = cached.get("detailed_model") or entry["model"]
        info_metrics = cached.get("info_metrics")
        if not info_metrics:
            return False
        entry["metrics"].update(info_metrics)
        return True

    @staticmethod
    def _build_device_entry(sn, device_data, now):
        """Build a standardized device entry dictionary from raw API data."""
        dev_type = str(device_data.get("deviceType") or "UNKNOWN").upper()
        friendly_name = (
            DEVICE_TYPE_MAP.get(dev_type) or dev_type.replace("_", " ").title()
        )

        device_name = device_data.get("deviceName") or device_data.get("alias")
        if not device_name:
            device_name = f"{friendly_name} {sn}"

        entry = {
            "sn": sn,
            "device_name": device_name,
            "model": friendly_name,
            "device_type_code": dev_type,
            "sw_version": device_data.get("swVer"),
            "hw_version": device_data.get("hwVer"),
            "metrics": {"last_seen": now},
        }

        return entry, dev_type

    # ── Device Control API ──────────────────────────────────────────────

    async def set_device_control(
        self, device_sn: str, control_map: dict[int | str, str]
    ) -> dict:
        """Send a controlMap write to a device.

        Endpoint: POST /api/device/v2/control
        Body: {"deviceControlMap": {"<sn>": {"<controlId>": <value>, ...}}}

        control_map keys are HYXI controlIds (1020/1021/1062/1063/1064/1065/...).
        Values are strings per the developer docs ('' for idle/self-consumption,
        a wattage like '100' for 1063/1064, '0'/'1' for switches).

        Raises:
            ControlNotForwardedError: HYXI accepted the command but did not
                forward it to the device (its traceId is "SKIPPED"). VPP
                control commands (1062-1068) are only forwarded for
                credentials with VPP authorization for the device.
            ControlError: the request failed or was rejected.
        """
        if not control_map:
            _LOGGER.warning("set_device_control called with empty settings")
            return {}

        path = "/api/device/v2/control"
        controls = {str(k): v for k, v in control_map.items()}
        body = {"deviceControlMap": {device_sn: controls}}
        _LOGGER.debug("HYXI CONTROL request for %s: %s", _mask_id(device_sn), controls)
        res = await self._execute_with_auth_retry(
            "POST", path, self.ControlError, json=body
        )
        if _control_skipped(res):
            raise self.ControlNotForwardedError(
                f"HYXI accepted control {', '.join(controls)} "
                "but did not forward it to the device, as it does for VPP "
                "control commands when the API credentials are not "
                f"VPP-authorized for the device (requestId {res.get('requestId')})",
                res,
            )
        return res

    async def query_control_result(self, trace_id: str) -> dict:
        """Query the execution result of a previously issued control instruction.

        Endpoint: POST /api/device/v1/obtain
        Body: {"traceId": "<trace_id>"}

        trace_id is the `traceId` returned in `data` by `set_device_control`.
        The response's ``data["result"]`` is one of: "2" (issuing), "3"
        (success/completed), "6" (failure).
        """
        if not isinstance(trace_id, str) or not trace_id.strip():
            raise ValueError("trace_id must be a non-empty string")

        path = "/api/device/v1/obtain"
        body = {"traceId": trace_id}
        _LOGGER.debug("HYXI CONTROL_RESULT request for traceId %s", _mask_id(trace_id))
        return await self._execute_with_auth_retry(
            "POST", path, self.ControlError, json=body
        )

    # ── Subscription API ────────────────────────────────────────────────

    async def _post_subscription(self, path: str, body: dict) -> dict:
        """Send an authenticated subscription request."""
        _LOGGER.debug("HYXI subscription request to %s", path)
        return await self._execute_with_auth_retry(
            "POST", path, self.SubscriptionError, json=body
        )

    async def _subscribe(self, path: str, body: dict) -> SubscribeResult:
        """Make a subscription, returning the code HYXI gave it."""
        res = await self._post_subscription(path, body)
        request_id = _text(res.get("requestId"))
        code = _subscribe_code(res.get("data"))
        if code is None:
            raise self.SubscriptionError(
                f"HYXI returned no subscription code from {path} "
                f"(requestId {request_id})"
            )
        return SubscribeResult(subscribe_code=code, request_id=request_id)

    @staticmethod
    def _validate_subscription_device_sns(device_sn_list: list[str]) -> None:
        """Validate subscription device SN list constraints."""
        if not device_sn_list:
            raise ValueError("device_sn_list must contain at least one device SN")
        if len(device_sn_list) > 1000:
            raise ValueError("device_sn_list cannot contain more than 1000 device SNs")

    @staticmethod
    def _validate_callback_url(callback_url: str) -> str:
        """Return the subscriber callback URL without surrounding whitespace,
        after checking it is an HTTPS URL with a host, a valid port if any,
        and no credentials: HYXI sends each push with the AccessKey in its
        headers, and lists the URL with the subscription."""
        url = (callback_url or "").strip()
        if not url:
            raise ValueError("callback_url must be a non-empty string")
        invalid = "callback_url must be a valid https URL"
        try:
            parsed = urlparse(url)
            if not (
                parsed.scheme == "https"
                and parsed.hostname
                and parsed.port != 0
                and parsed.username is None
                and parsed.password is None
            ):
                raise ValueError(invalid)
        except ValueError as err:
            raise ValueError(invalid) from err
        return url

    @staticmethod
    def _validate_post_rate_ms(post_rate: int) -> None:
        """Validate millisecond subscription push rate."""
        if not 5000 <= post_rate <= 3600000:
            raise ValueError("post_rate must be between 5000 and 3600000 milliseconds")

    async def subscribe_real_time_data(
        self,
        callback_url: str,
        device_sn_list: list[str],
        post_rate: int,
        data_code_list: list[str] | None = None,
    ) -> SubscribeResult:
        """Subscribe to real-time device data notifications.

        Endpoint: POST /api/subscribe/v1/realTimeData

        Raises:
            ValueError: an argument is out of range or the URL isn't https.
            SubscriptionError: HYXI refused it or returned no subscription code.
            aiohttp.ClientError, TimeoutError: HYXI could not be reached.
        """
        callback_url = self._validate_callback_url(callback_url)
        self._validate_subscription_device_sns(device_sn_list)
        self._validate_post_rate_ms(post_rate)

        body: dict[str, Any] = {
            "callBackUrl": callback_url,
            "deviceSnList": device_sn_list,
            "postRate": int(post_rate),
        }
        if data_code_list is not None:
            body["dataCodeList"] = data_code_list

        return await self._subscribe("/api/subscribe/v1/realTimeData", body)

    async def subscribe_alarm(
        self,
        callback_url: str,
        device_sn_list: list[str],
        post_rate: int,
        alarm_code_list: list[str] | None = None,
    ) -> SubscribeResult:
        """Subscribe to device alarm notifications.

        Endpoint: POST /api/subscribe/v1/alarm

        Raises:
            ValueError: an argument is out of range or the URL isn't https.
            SubscriptionError: HYXI refused it or returned no subscription code.
            aiohttp.ClientError, TimeoutError: HYXI could not be reached.
        """
        callback_url = self._validate_callback_url(callback_url)
        self._validate_subscription_device_sns(device_sn_list)
        self._validate_post_rate_ms(post_rate)

        body: dict[str, Any] = {
            "callBackUrl": callback_url,
            "deviceSnList": device_sn_list,
            "postRate": int(post_rate),
        }
        if alarm_code_list is not None:
            body["alarmCodeList"] = alarm_code_list

        return await self._subscribe("/api/subscribe/v1/alarm", body)

    async def subscribe_fm_real_time_data(
        self,
        callback_url: str,
        device_sn_list: list[str],
        post_rate: int,
    ) -> SubscribeResult:
        """Subscribe to FCAS/frequency modulation real-time device data.

        Endpoint: POST /api/subscribe/v1/FMRealTimeData

        Args:
            post_rate: Push rate in hours. Must be between 1 and 6.

        Raises:
            ValueError: an argument is out of range or the URL isn't https.
            SubscriptionError: HYXI refused it or returned no subscription code.
            aiohttp.ClientError, TimeoutError: HYXI could not be reached.
        """
        callback_url = self._validate_callback_url(callback_url)
        self._validate_subscription_device_sns(device_sn_list)
        if not 1 <= post_rate <= 6:
            raise ValueError("post_rate must be between 1 and 6 hours")

        body = {
            "callBackUrl": callback_url,
            "deviceSnList": device_sn_list,
            "postRate": int(post_rate),
        }
        return await self._subscribe("/api/subscribe/v1/FMRealTimeData", body)

    async def list_subscriptions(
        self, device_sn: str | None = None
    ) -> list[Subscription]:
        """List the push subscriptions HYXI holds for these credentials.

        Endpoint: GET /api/subscribe/v1/list

        Without device_sn, every subscription for the credentials is
        listed; with it, HYXI returns only those associated with that
        device. Entries without a subscription code are left out.

        Raises:
            ValueError: device_sn is not a non-empty string.
            SubscriptionError: HYXI rejected the request, no token could be
                obtained, or the answer was not a list.
            aiohttp.ClientError, TimeoutError: HYXI could not be reached.
        """
        sn = None
        if device_sn is not None and (sn := _text(device_sn)) is None:
            raise ValueError("device_sn must be a non-empty string")
        _LOGGER.debug(
            "HYXI subscription list request for %s",
            _mask_id(sn) if sn else "all devices",
        )
        res = await self._execute_with_auth_retry(
            "GET",
            "/api/subscribe/v1/list",
            self.SubscriptionError,
            params={"deviceSn": sn} if sn else None,
        )
        data = res.get("data")
        if data is None:
            return []
        if not isinstance(data, list):
            raise self.SubscriptionError("subscription list is not a list")
        return [
            sub
            for item in data
            if isinstance(item, dict) and (sub := _subscription(item)) is not None
        ]

    async def cancel_subscription(self, subscribe_code: str) -> dict:
        """Cancel a subscription by subscription code.

        Endpoint: POST /api/subscribe/v1/cancel
        """
        if not subscribe_code or not subscribe_code.strip():
            raise ValueError("subscribe_code must be a non-empty string")

        return await self._post_subscription(
            "/api/subscribe/v1/cancel",
            {"subscribeCode": subscribe_code.strip()},
        )

    async def set_mode_idle(self, device_sn: str) -> dict:
        """Set inverter to Idle mode (controlId 1062).

        For **Three-Phase** devices (e.g. HYBRID_INVERTER).
        Battery neither charges nor discharges.
        """
        return await self.set_device_control(device_sn, {1062: ""})

    async def set_mode_charge(self, device_sn: str, watts: int) -> dict:
        """Set inverter to Charge mode (controlId 1063) with wattage.

        For **Three-Phase** devices (e.g. HYBRID_INVERTER).
        Battery charges using PV first; any shortfall is drawn from the grid.

        Args:
            device_sn: Device serial number.
            watts: Charge power in Watts. Must be a positive integer.
        """
        if watts <= 0:
            raise ValueError(f"watts must be a positive integer, got {watts}")
        return await self.set_device_control(device_sn, {1063: str(int(watts))})

    async def set_mode_discharge(self, device_sn: str, watts: int) -> dict:
        """Set inverter to Discharge mode (controlId 1064) with wattage.

        For **Three-Phase** devices (e.g. HYBRID_INVERTER).
        Battery discharges to cover household consumption first; excess is injected into the grid.

        Args:
            device_sn: Device serial number.
            watts: Discharge power in Watts. Must be a positive integer.
        """
        if watts <= 0:
            raise ValueError(f"watts must be a positive integer, got {watts}")
        return await self.set_device_control(device_sn, {1064: str(int(watts))})

    async def set_mode_self_consume(self, device_sn: str) -> dict:
        """Set inverter to Self-consumption mode (controlId 1065).

        For **Three-Phase** devices (e.g. HYBRID_INVERTER).
        Battery discharges only to match household demand. Excess PV is injected into the grid.
        """
        return await self.set_device_control(device_sn, {1065: ""})

    async def set_mode_self_consume_with_charging(self, device_sn: str) -> dict:
        """Set inverter to Self-consumption mode with PV battery charging (controlId 1066).

        For **Three-Phase** devices (e.g. HYBRID_INVERTER).
        PV powers the load first; surplus PV charges the battery. Once the
        battery is full, excess power is exported to the grid.
        PV power flow priority: Load > Bat > Grid.

        Unlike `set_mode_self_consume` (controlId 1065), this charges the
        battery from PV before exporting.
        """
        return await self.set_device_control(device_sn, {1066: ""})

    async def set_peak_shaving(self, device_sn: str, action: str) -> dict:
        """Set Peak Shaving control (controlId 1021).

        For **Single Phase** devices (e.g. ALL_IN_ONE). Used for VPP operations.
        All charge/discharge operations run at the inverter's full power.

        action: one of 'close', 'charge', 'discharge', 'stop', 'hold'
        """
        value = _PEAK_SHAVING_VALUES.get(action)
        if value is None:
            raise ValueError(
                f"Invalid peak shaving action '{action}'. "
                f"Must be one of: {', '.join(_PEAK_SHAVING_VALUES)}"
            )
        return await self.set_device_control(device_sn, {1021: value})

    async def set_frequency_control(self, device_sn: str, enabled: bool) -> dict:
        """Enable or disable Frequency Control (controlId 1020).

        For **Single Phase** devices (e.g. ALL_IN_ONE).
        Used for VPP business and FCAS response functionality.
        """
        return await self.set_device_control(device_sn, {1020: "1" if enabled else "0"})

    # ── Microinverter Controls ───────────────────────────────────────────

    async def set_micro_power(self, device_sn: str, power_on: bool) -> dict:
        """Turn on or off a Microinverter (controlId 3011).

        For **MICRO_INVERTER** devices.

        Args:
            device_sn: Device serial number.
            power_on: True to turn on ("1"), False to turn off ("0").
        """
        return await self.set_device_control(
            device_sn, {3011: "1" if power_on else "0"}
        )

    async def set_micro_power_limit(self, device_sn: str, percentage: int) -> dict:
        """Set Maximum Power Limitation for a Microinverter (controlId 3012).

        For **MICRO_INVERTER** devices.
        Actual power limit = percentage * rated power.

        Args:
            device_sn: Device serial number.
            percentage: Power limit as a percentage of rated power (0-100).
        """
        if not 0 <= percentage <= 100:
            raise ValueError(f"percentage must be between 0 and 100, got {percentage}")
        return await self.set_device_control(device_sn, {3012: str(int(percentage))})

    async def restart_device(self, device_sn: str) -> dict:
        """Restart a Microinverter (controlId 3013).

        For **MICRO_INVERTER** devices.
        """
        return await self.set_device_control(device_sn, {3013: "1"})

    # ── Micro ESS Controls ───────────────────────────────────────────────

    async def set_micro_ess_power(self, device_sn: str, power_on: bool) -> dict:
        """Turn on or off a Micro ESS (controlId 1011).

        For **MICRO_ESS** devices (e.g. AC-coupled battery units such as
        HYX-MS3000AC). Unlike the other Energy Storage Control instructions
        (1020/1021/1062-1066), this control has no PV dependency, so it
        applies to AC-coupled units with no photovoltaic input.

        Args:
            device_sn: Device serial number.
            power_on: True to turn on ("1"), False to turn off ("0").
        """
        return await self.set_device_control(
            device_sn, {1011: "1" if power_on else "0"}
        )

    # ── Alarm Controls ───────────────────────────────────────────────────

    async def alter_alarm(self, alarm_ids: list[int]) -> dict:
        """Process/Acknowledge alarm information.

        Endpoint: POST /api/alarm/v1/alterAlarm
        Body: {"ids": [id1, id2, ...], "state": 1}
        """
        path = "/api/alarm/v1/alterAlarm"
        body = {
            "ids": alarm_ids,
            "state": 1,
        }
        _LOGGER.debug(
            "HYXI ALTER_ALARM request for ids %s: %s",
            alarm_ids,
            body,
        )
        return await self._execute_with_auth_retry(
            "POST", path, self.ControlError, json=body
        )

    @staticmethod
    def compute_derived_metrics(m_raw: dict, device_type: str = "") -> dict:
        """Calculate derived metrics (grid import/export, bat charging/discharging, etc.) from raw metrics.

        Precondition: for Micro ESS/Halo device types, `m_raw["gridP"]` must
        already be in kW (see _normalize_micro_ess_gridp). Both of this
        SDK's own ingestion paths (_fetch_device_metrics, process_push_data)
        guarantee that before storing metrics, so re-deriving from
        already-stored/merged metrics -- e.g. a caller recomputing derived
        sensors after merging cached and freshly-fetched metrics -- is safe.
        Calling this directly on freshly-parsed raw API data that bypassed
        both ingestion paths is not.
        """
        return _compute_derived_metrics(m_raw, device_type)

    def process_push_data(
        self,
        payload: dict,
        existing_metrics: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Process real-time push data from HYXI Cloud.

        Parses the flat push payload, matches it to the discovery cache,
        filters collector metrics, and computes derived metrics. Only the
        newest reading of each device is used, and a device is left out when
        that reading is not newer than the ``last_seen`` in
        ``existing_metrics``.

        Returns a dictionary of:
        {
            "device_sn": {
                "sn": "device_sn",
                "metrics": { ... },
                "model": "...",
                "device_type_code": "..."
            }
        }
        """
        if not isinstance(payload, dict):
            _LOGGER.warning("HYXI Push: Payload is not a dictionary")
            return {}

        data_list = payload.get("dataList")
        if not isinstance(data_list, list):
            _LOGGER.warning("HYXI Push: dataList is missing or not a list")
            return {}

        now_utc = datetime.now(UTC)
        newest = _newest_push_readings(data_list, now_utc)

        results = {}
        for sn, (last_seen, device, grid_power_converted) in newest.items():
            held_last_seen = _held_last_seen(existing_metrics, sn)
            if held_last_seen is not None and last_seen <= held_last_seen:
                _LOGGER.debug(
                    "HYXI push: reading for %s is not newer than the held one",
                    _mask_id(sn),
                )
                continue

            # Retrieve info from discovery cache
            device_info = self._discovery_cache.get("device_info", {}).get(sn, {})
            device_type = str(device_info.get("device_type_code") or "")
            if not device_info:
                _LOGGER.debug(
                    "HYXI push: no discovery-cache entry for %s, device_type unknown",
                    _mask_id(sn),
                )

            _normalize_raw_metrics(device, device_type, skip_gridp=grid_power_converted)

            raw_metrics = _extract_raw_push_metrics(device)

            merged_metrics = _merge_push_metrics(
                sn, raw_metrics, device_type, existing_metrics
            )
            merged_metrics["last_seen"] = last_seen.isoformat()

            # Compute derived metrics on the full merged dataset
            derived = _compute_derived_metrics(merged_metrics, device_type)
            merged_metrics.update(derived)

            results[sn] = {
                "sn": sn,
                "metrics": merged_metrics,
                "model": device_info.get("detailed_model")
                or device_info.get("model", "Unknown"),
                "device_type_code": device_info.get("device_type_code", "Unknown"),
            }

        _LOGGER.debug("HYXI push: processed %d devices", len(results))
        return results

    def process_alarm_push_data(self, payload: dict) -> dict[str, list[dict]]:
        """Process alarm push data from HYXI Cloud.

        Parses the alarm push callback payload and returns a dict mapping
        device SN to a list of alarm records in the same shape that
        coordinator.data[sn]["alarms"] uses during polling.

        Alarm push payload shape (dataList item):
            {
                "deviceSn": "...",
                "alarmCode": "1234",
                "alarmName": "Over temperature alarm",
                "alarmState": "1",        # "0"=resolved, "1"/"2"=active
                "alarmTime": 1712728593000,   # ms epoch
                "endTime": null or ms epoch,
                "happenTime": 1712728593000,  # alternative field name
            }

        Returns:
            {
                "device_sn": [
                    {"alarmCode": "1234", "alarmName": "...", "alarmState": "1", ...}
                ]
            }
        """
        if not isinstance(payload, dict):
            _LOGGER.warning("HYXI Alarm Push: Payload is not a dictionary")
            return {}

        data_list = payload.get("dataList")
        if not isinstance(data_list, list):
            _LOGGER.warning("HYXI Alarm Push: dataList is missing or not a list")
            return {}

        results: dict[str, list[dict]] = {}

        for item in data_list:
            if not isinstance(item, dict):
                continue

            sn = item.get("deviceSn")
            if not sn:
                continue

            alarm_code = f"{item.get('alarmCode', '')}"

            # Resolve alarm name: use payload name if present, fall back to ALARM_CODE_MAP
            alarm_name = item.get("alarmName") or ALARM_CODE_MAP.get(
                alarm_code, f"Unknown alarm ({alarm_code})"
            )

            # Normalise state — push may use "alarmState" or "happenState"
            alarm_state = item.get("alarmState") or item.get("happenState")

            # Normalise time fields — push may use "alarmTime" or "happenTime"
            alarm_time = item.get("alarmTime") or item.get("happenTime")
            end_time = item.get("endTime") or item.get("recoverTime")

            alarm_record = {
                "alarmCode": alarm_code,
                "alarmName": alarm_name,
                "alarmState": alarm_state,
                "alarmTime": alarm_time,
                "endTime": end_time,
            }

            results.setdefault(sn, []).append(alarm_record)
            _LOGGER.debug(
                "HYXI Alarm Push: %s — code %s (%s) state=%s",
                _mask_id(sn),
                alarm_code,
                alarm_name,
                alarm_state,
            )

        return results
