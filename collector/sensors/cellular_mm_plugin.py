#!/usr/bin/env python3
"""
Cellular ModemManager Sensor Plugin (v3.0)
Captures everything ModemManager exposes for the LTE modem:
  - Hardware fingerprint (mfr/model/fw/hw_rev/IMEI)
  - SIM identity (IMSI/ICCID/operator)
  - Network state (operator, registration, access tech, generation)
  - 3GPP cell info (MCC, MNC, LAC, TAC, Cell ID, global ID)
  - Extended LTE signal metrics (RSSI, RSRP, RSRQ, SNR) via --signal-get
  - Modem GPS (lat/lon/alt + raw NMEA when fix available)
  - Active bearer (iface, APN, IP type, address, neg uplink/downlink, MTU, session age)

Privacy posture:
  This is YOUR modem and YOUR location — recorded at full precision.
  No third-party data is touched (no SMS bodies read, no neighbor-cell scans).
  Tower IDs (LAC/TAC/CellID) are operator infrastructure, not subscriber PII.
"""
import re
import shutil
import subprocess
from typing import Dict, Optional, Tuple

from sensors.base import BaseSensor


ANSI_RE = re.compile(r"\x1b\[\d+m")


def _strip_ansi(s: str) -> str:
    return ANSI_RE.sub("", s).strip()


def _run(cmd, timeout=8) -> str:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.stdout if r.returncode == 0 else ""
    except Exception:
        return ""


def _f(text: str, pattern: str, cast=str, default=None):
    m = re.search(pattern, text)
    if not m:
        return default
    try:
        return cast(m.group(1).strip())
    except Exception:
        return default


def _nmea_to_decimal(value: str, hemi: str) -> Optional[float]:
    """Convert NMEA ddmm.mmmm / dddmm.mmmm + N/S/E/W to signed decimal degrees."""
    if not value or not hemi:
        return None
    try:
        if "." not in value:
            return None
        dot = value.index(".")
        deg_len = dot - 2
        if deg_len < 1:
            return None
        deg = int(value[:deg_len])
        minutes = float(value[deg_len:])
        decimal = deg + minutes / 60.0
        if hemi.upper() in ("S", "W"):
            decimal = -decimal
        return decimal
    except Exception:
        return None


class CellularMMSensor(BaseSensor):
    """Cellular + modem GPS via ModemManager."""

    name = "cellular_mm"
    description = "LTE modem state, cell tower, extended signal metrics, and modem GPS via ModemManager"
    version = "3.0"

    default_config = {
        "enabled": True,
        "interval": 30,
        "priority": 3,
        "modem_index": 0,
        "scan_timeout": 10,
        "enable_gps": True,
        "signal_refresh_s": 5,
        "include_nmea_raw": True,
    }

    def __init__(self, config: Dict, hardware: Optional[Dict] = None):
        super().__init__(config, hardware)
        self.modem_index = self.config.get("modem_index", 0)
        self._location_caps_cached: Optional[str] = None

    # ---------- Lifecycle ----------

    def initialize(self) -> bool:
        if not shutil.which("mmcli"):
            return False
        # Best-effort: enable extended-signal polling and GPS sources
        idx = str(self.modem_index)
        _run(["mmcli", "-m", idx, "--signal-setup", str(int(self.config["signal_refresh_s"]))])
        if self.config.get("enable_gps", True):
            _run(["mmcli", "-m", idx, "--location-enable-3gpp",
                  "--location-enable-gps-nmea", "--location-enable-gps-raw"])
            _run(["mmcli", "-m", idx, "--location-set-gps-refresh-rate=1"])
        # Cache capability text for validate()
        self._location_caps_cached = _run(["mmcli", "-m", idx, "--location-status"])
        return True

    def validate(self) -> Tuple[bool, str]:
        if not shutil.which("mmcli"):
            return False, "mmcli not found (install modemmanager)"
        idx = str(self.modem_index)
        if not _run(["mmcli", "-m", idx]):
            return False, f"Modem {idx} not found"
        caps = self._location_caps_cached or _run(["mmcli", "-m", idx, "--location-status"])
        if "3gpp-lac-ci" not in caps:
            return False, "3GPP LAC-CI capability missing"
        if "enabled: " not in caps or "3gpp-lac-ci" not in caps.split("enabled:", 1)[1]:
            return False, "3GPP location not enabled (run --location-enable-3gpp)"
        return True, f"Modem {idx} OK ({'+gps' if 'gps-nmea' in caps else 'cell-only'})"

    # ---------- Data sources ----------

    def _hardware_block(self, modem_text: str) -> Dict:
        return {
            "manufacturer": _f(modem_text, r"manufacturer:\s+(.+)"),
            "model": _f(modem_text, r"model:\s+(.+)"),
            "firmware": _f(modem_text, r"firmware revision:\s+(\S+)"),
            "hw_revision": _f(modem_text, r"h/w revision:\s+(\S+)"),
            "imei": _f(modem_text, r"equipment id:\s+(\d+)"),
            "device_id": _f(modem_text, r"device id:\s+([0-9a-f]+)"),
            "primary_port": _f(modem_text, r"primary port:\s+(\S+)"),
        }

    def _status_block(self, modem_text: str) -> Dict:
        state = _f(modem_text, r"state:\s+(.+)")
        if state:
            state = _strip_ansi(state)
        sig_pct = _f(modem_text, r"signal quality:\s+(\d+)%", int)
        access = _f(modem_text, r"access tech:\s+(\S+)")
        gen = None
        if access:
            a = access.lower()
            gen = ("5G" if ("5g" in a or "nr" in a)
                   else "4G" if "lte" in a
                   else "3G" if ("umts" in a or "hspa" in a)
                   else "2G" if ("gsm" in a or "edge" in a)
                   else "unknown")
        return {
            "state": state,
            "power_state": _f(modem_text, r"power state:\s+(\S+)"),
            "access_tech": access,
            "generation": gen,
            "signal_quality_pct": sig_pct,
        }

    def _lock_block(self, modem_text: str) -> Dict:
        """Capture lock requirement, per-lock retry counters, and enforced locks.

        lock_state values commonly seen:
          none, sim-pin, sim-pin2, sim-puk, sim-puk2,
          ph-sim-pin, ph-net-pin (carrier lock), ph-net-sub-pin, ph-sp-pin, ph-corp-pin
        Lock impact ranges from "blocks everything" (sim-pin) to "only blocks
        FDN/AoC/call-barring" (sim-pin2 — irrelevant for data-only modems).
        """
        # Word boundary so we match "lock:" but not "unlock retries:" on the next line.
        lock_state = _f(modem_text, r"\block:\s+(\S+)")
        # unlock retries can have multiple entries:
        #   unlock retries: sim-pin (3), sim-puk (10)
        retries: Dict[str, int] = {}
        m = re.search(r"unlock retries:\s+(.+)", modem_text)
        if m:
            for tok in re.finditer(r"([a-z0-9\-]+)\s*\((\d+)\)", m.group(1)):
                retries[tok.group(1)] = int(tok.group(2))
        # enabled locks line: "enabled locks: fixed-dialing"
        enabled_raw = _f(modem_text, r"enabled locks:\s+(.+)") or ""
        enabled = [s.strip() for s in re.split(r"[,\s]+", enabled_raw) if s.strip()]
        return {
            "lock_state": lock_state,
            "unlock_retries": retries or None,
            "enabled_locks": enabled or None,
            "data_blocked": lock_state in ("sim-pin", "sim-puk", "ph-sim-pin",
                                           "ph-net-pin", "ph-net-sub-pin",
                                           "ph-sp-pin", "ph-corp-pin"),
        }

    def _network_block(self, modem_text: str) -> Dict:
        return {
            "operator_id": _f(modem_text, r"operator id:\s+(\d+)"),
            "operator_name": _f(modem_text, r"operator name:\s+(.+)"),
            "registration": _f(modem_text, r"registration:\s+(\S+)"),
            "packet_service": _f(modem_text, r"packet service state:\s+(\S+)"),
        }

    def _cell_block(self, location_text: str) -> Dict:
        mcc = _f(location_text, r"operator mcc:\s+(\d+)", int)
        mnc = _f(location_text, r"operator mnc:\s+(\d+)", int)
        lac = _f(location_text, r"location area code:\s+([0-9A-Fa-f]+)")
        tac = _f(location_text, r"tracking area code:\s+([0-9A-Fa-f]+)")
        cid = _f(location_text, r"cell id:\s+([0-9A-Fa-f]+)")
        out = {
            "mcc": mcc,
            "mnc": mnc,
            "lac": lac,
            "lac_decimal": int(lac, 16) if lac else None,
            "tac": tac,
            "tac_decimal": int(tac, 16) if tac else None,
            "cell_id": cid,
            "cell_id_decimal": int(cid, 16) if cid else None,
        }
        if mcc is not None and mnc is not None and cid:
            out["cell_global_id"] = f"{mcc}-{mnc}-{lac or 'XXXX'}-{cid}"
        return out

    def _signal_block(self, signal_text: str) -> Dict:
        return {
            "rssi_dbm": _f(signal_text, r"rssi:\s+(-?[\d.]+)\s*dBm", float),
            "rsrp_dbm": _f(signal_text, r"rsrp:\s+(-?[\d.]+)\s*dBm", float),
            "rsrq_db":  _f(signal_text, r"rsrq:\s+(-?[\d.]+)\s*dB", float),
            "snr_db":   _f(signal_text, r"s/n:\s+(-?[\d.]+)\s*dB", float),
        }

    def _gps_block(self, location_text: str) -> Dict:
        gps = {
            "utc": _f(location_text, r"utc:\s+(\S+)"),
            "latitude": _f(location_text, r"latitude:\s+(-?[\d.]+)", float),
            "longitude": _f(location_text, r"longitude:\s+(-?[\d.]+)", float),
            "altitude_m": _f(location_text, r"altitude:\s+(-?[\d.]+)", float),
            "fix": False,
            "fix_quality": None,
            "satellites": None,
            "hdop": None,
            "speed_knots": None,
            "course_deg": None,
        }
        # Parse NMEA block (modem outputs GGA/RMC/GSA/GSV/VTG, plus GLONASS GLGSV)
        nmea_lines = []
        for line in location_text.splitlines():
            for token in line.split():
                if token.startswith("$"):
                    nmea_lines.append(token.split("*")[0])

        # Track best satellite SNR for diagnostic even without fix
        best_snr = 0
        sats_in_view = 0

        for sentence in nmea_lines:
            parts = sentence.split(",")
            tag = parts[0]
            if tag.endswith("GGA") and len(parts) >= 9:
                # $..GGA,utc,lat,N/S,lon,E/W,fix,sats,hdop,alt,...
                try:
                    fix_q = int(parts[6]) if parts[6] else 0
                    gps["fix_quality"] = fix_q
                    gps["fix"] = fix_q > 0
                    if parts[7]:
                        gps["satellites"] = int(parts[7])
                    if parts[8]:
                        gps["hdop"] = float(parts[8])
                    if fix_q > 0 and gps["latitude"] is None:
                        gps["latitude"] = _nmea_to_decimal(parts[2], parts[3])
                        gps["longitude"] = _nmea_to_decimal(parts[4], parts[5])
                        if parts[9]:
                            gps["altitude_m"] = float(parts[9])
                except Exception:
                    pass
            elif tag.endswith("RMC") and len(parts) >= 9:
                # $..RMC,utc,A/V,lat,N/S,lon,E/W,speed,course,date,...
                try:
                    if parts[2] == "A":
                        gps["fix"] = True
                        if parts[7]:
                            gps["speed_knots"] = float(parts[7])
                        if parts[8]:
                            gps["course_deg"] = float(parts[8])
                except Exception:
                    pass
            elif tag.endswith("GSV") and len(parts) >= 4:
                # $..GSV,total_msgs,msg_num,sats_in_view,[prn,el,az,snr]*4
                try:
                    sats_in_view = max(sats_in_view, int(parts[3] or 0))
                    for i in range(4, len(parts) - 3, 4):
                        snr = parts[i + 3].split("*")[0]
                        if snr.isdigit():
                            best_snr = max(best_snr, int(snr))
                except Exception:
                    pass

        gps["sats_in_view"] = sats_in_view or None
        gps["best_snr_db"] = best_snr or None

        # Quality tier — separates real outdoor fixes from cached/default positions.
        # Modem GPS modules sometimes report a stale lat/lon with HDOP in the hundreds
        # and 2 sats; that's not a usable position.
        sats = gps.get("satellites") or 0
        hdop = gps.get("hdop")
        if not gps["fix"]:
            tier = "no_fix"
        elif hdop is None or hdop > 50 or sats < 4:
            tier = "stale_or_cached"
        elif hdop > 20:
            tier = "very_low"
        elif hdop > 10:
            tier = "low"
        elif hdop > 5:
            tier = "moderate"
        else:
            tier = "good"
        gps["fix_quality_tier"] = tier
        gps["fix_usable"] = tier in ("good", "moderate", "low")

        if self.config.get("include_nmea_raw", True):
            gps["nmea_raw"] = nmea_lines

        return gps

    def _bearer_block(self) -> Dict:
        # Discover bearer path from modem detail
        modem_text = _run(["mmcli", "-m", str(self.modem_index)])
        m = re.search(r"/Bearer/(\d+)", modem_text)
        if not m:
            return {}
        b_idx = m.group(1)
        text = _run(["mmcli", "-b", b_idx])
        if not text:
            return {}
        return {
            "bearer_index": int(b_idx),
            "connected": "connected: yes" in text,
            "interface": _f(text, r"interface:\s+(\S+)"),
            "apn": _f(text, r"apn:\s+(\S+)"),
            "ip_type": _f(text, r"ip type:\s+(\S+)"),
            "address": _f(text, r"address:\s+(\S+)"),
            "prefix": _f(text, r"prefix:\s+(\d+)", int),
            "gateway": _f(text, r"gateway:\s+(\S+)"),
            "mtu": _f(text, r"mtu:\s+(\d+)", int),
            "uplink_bps": _f(text, r"uplink-speed:\s+(\d+)", int),
            "downlink_bps": _f(text, r"downlink-speed:\s+(\d+)", int),
            "duration_s": _f(text, r"\bduration:\s+(\d+)", int),
            "total_duration_s": _f(text, r"total-duration:\s+(\d+)", int),
        }

    def _sim_block(self) -> Dict:
        modem_text = _run(["mmcli", "-m", str(self.modem_index)])
        m = re.search(r"/SIM/(\d+)", modem_text)
        if not m:
            return {}
        sim_idx = m.group(1)
        text = _run(["mmcli", "-i", sim_idx])
        return {
            "sim_index": int(sim_idx),
            "active": "active: yes" in text,
            "imsi": _f(text, r"imsi:\s+(\d+)"),
            "iccid": _f(text, r"iccid:\s+(\d+)"),
            "operator_id": _f(text, r"operator id:\s+(\d+)"),
            "operator_name": _f(text, r"operator name:\s+(.+)"),
        }

    # ---------- Public ----------

    def collect(self) -> Dict:
        try:
            idx = str(self.modem_index)
            modem_text = _run(["mmcli", "-m", idx])
            location_text = _run(["mmcli", "-m", idx, "--location-get"],
                                 timeout=self.config.get("scan_timeout", 10))
            signal_text = _run(["mmcli", "-m", idx, "--signal-get"])

            data = {
                "hardware": self._hardware_block(modem_text),
                "status": self._status_block(modem_text),
                "lock": self._lock_block(modem_text),
                "network": self._network_block(modem_text),
                "cell": self._cell_block(location_text),
                "lte_signal": self._signal_block(signal_text),
                "gps": self._gps_block(location_text),
                "sim": self._sim_block(),
                "bearer": self._bearer_block(),
            }

            valid = bool(data["cell"].get("cell_id") or data["status"].get("state") == "connected")
            return self._create_result(
                valid=valid,
                data=data,
                metadata={"modem_index": self.modem_index, "source": "modemmanager",
                          "plugin_version": self.version},
            )
        except Exception as e:
            return self._create_result(valid=False, errors=[str(e)])

    def get_schema(self) -> Dict:
        return {
            "hardware": "dict — manufacturer, model, firmware, hw_revision, imei, device_id, primary_port",
            "status": "dict — state, power_state, access_tech, generation, signal_quality_pct",
            "lock": "dict — lock_state (none/sim-pin/sim-pin2/sim-puk/ph-net-pin/...), unlock_retries{kind:count}, enabled_locks[], data_blocked(bool)",
            "network": "dict — operator_id, operator_name, registration, packet_service",
            "cell": "dict — mcc, mnc, lac(+decimal), tac(+decimal), cell_id(+decimal), cell_global_id",
            "lte_signal": "dict — rssi_dbm, rsrp_dbm, rsrq_db, snr_db",
            "gps": "dict — utc, latitude, longitude, altitude_m, fix(bool), fix_quality, satellites, hdop, speed_knots, course_deg, nmea_raw[]",
            "sim": "dict — imsi, iccid, operator_id, operator_name, active",
            "bearer": "dict — interface, apn, ip_type, address, gateway, mtu, uplink_bps, downlink_bps, duration_s",
        }


if __name__ == "__main__":
    import json
    s = CellularMMSensor({})
    s.initialize()
    ok, msg = s.validate()
    print(f"validate: {ok} — {msg}")
    print(json.dumps(s.collect(), indent=2, default=str))
