"""BoxDeck controller: detect dishes per DiSEqC port, apply the tuner setup, scan, and
check favourites lists. Everything runs on the Enigma2 main loop (timers and callbacks);
the only blocking work, tuning the frontend directly, runs in worker.py as a child process."""
from __future__ import annotations
import json
import os
import re
import shutil
import time
from collections.abc import Callable, Iterable
from typing import Any

from enigma import eComponentScan, eConsoleAppContainer, eDVBDB, eDVBResourceManager, eTimer

from Components.config import config, configfile
from Components.NimManager import nimmanager

VERSION = "1.6.0"  # the package's too (tools/make_ipk.py)
PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
WORKER = os.path.join(PLUGIN_DIR, "worker.py")
E2DIR = "/etc/enigma2"
BACKUP_DIR = os.path.join(E2DIR, "boxdeck-backup")
PORTS = "ABCD"
NOTHING = 3601
LOG_LINES = 300
STARTED = time.time()  # when Enigma2 loaded the plugin: changes with every restart of the GUI

# Types (checked by mypy on the PC, see mypy.ini; Python ignores them when the code runs)
ServiceKey = tuple[int, int, int, int]  # (sid, tsid, onid, namespace): a channel in the channel list
BouquetEntry = tuple[int, str, str]  # (line index in the file, service reference, description)
Json = dict[str, Any]  # a JSON object, as the API sends and receives it
Session = Any  # Enigma2's session object (Enigma2's modules have no type information)


def log(msg: str) -> None:
    print("[BoxDeck] %s" % msg)


class Later(object):
    """Calls fn in so many seconds, unless cancelled. Instead of Twisted's callLater: on OpenPLi the
    web server's event loop can sleep past its own timers while nothing else happens (streams then
    started late or never). Enigma2's timer keeps the time; callFromThread wakes the loop, so what fn
    starts there (a connection uses callLater too) runs at once."""
    _pending: set["Later"] = set()  # a timer nothing holds is destroyed and never fires

    def __init__(self, seconds: float, fn: Callable[[], object]) -> None:
        self.fn = fn
        self.timer = eTimer()
        self.timer.callback.append(self._fire)
        Later._pending.add(self)
        self.timer.start(int(seconds * 1000), True)

    def _fire(self) -> None:
        from twisted.internet import reactor
        reactor.callFromThread(self._run)

    def _run(self) -> None:
        if self in Later._pending:
            Later._pending.discard(self)
            self.fn()

    def cancel(self) -> None:
        self.timer.stop()
        Later._pending.discard(self)


def _read_lines(path: str) -> list[str]:
    """The lines of an Enigma2 text file (without line ends); the file is closed before returning."""
    with open(path, encoding="utf-8", errors="replace") as f:
        return f.read().split("\n")


INFO_FILE = "/usr/lib/enigma.info"  # what the image says of the receiver: key='value' lines
MODEL_FILES = ["/proc/stb/info/vumodel", "/proc/stb/info/model", "/proc/stb/info/boxtype"]  # images without it


def box_name() -> str:
    """The receiver's brand and model, for the page."""
    try:
        info = dict(re.findall(r"^(\w+)='([^']*)'", "\n".join(_read_lines(INFO_FILE)), re.M))
    except OSError:
        info = {}
    brand, model = info.get("displaybrand", "").strip(), info.get("displaymodel", "").strip()
    if brand.isupper() and len(brand) > 4:
        brand = brand.capitalize()  # all capitals: a word, not initials
    if model:
        return model if model.lower().startswith(brand.lower()) else "%s %s" % (brand, model)
    for path in MODEL_FILES:
        try:
            model = _read_lines(path)[0].strip()
        except OSError:
            continue
        if model:
            return model
    return "Enigma2 receiver"


def fix_mojibake(s: str) -> str:
    """Some broadcasters send EPG text in UTF-8 without saying so, and Enigma2 decodes it as
    Latin-1: "Série" arrives as "SÃ©rie". Undo that when the text round-trips cleanly (its
    characters are all Latin-1 or cp1252 and those bytes are valid UTF-8). Correct text never
    does (a lone "é" is byte E9, not valid UTF-8), so it comes back unchanged. Run it on the raw
    text, before control characters are stripped: "É" arrives as "Ã" plus control char 0x89."""
    if not s or s.isascii():
        return s
    for enc in ("latin-1", "cp1252"):
        try:
            t = s.encode(enc).decode("utf-8")
        except UnicodeError:
            continue
        if t != s:
            return t
    # A text that also holds correct accents (or characters mangled some other way) doesn't
    # round-trip as a whole: repair just the pairs "Ã" or "Â" + a character that was a UTF-8
    # continuation byte (UTF-8 for U+0080-U+00FF: é, à, «, °…), which correct text practically
    # never contains.
    return _MOJIBAKE_PAIR.sub(_repair_pair, s)


_MOJIBAKE_PAIR = re.compile("[\u00c2\u00c3].")
# Tables the second byte was read with: Latin-1 and cp1252, and ISO 8859-14 (seen on TMC: "è",
# C3 A8, arrived as "Ã" + "Ẁ").
_PAIR_TABLES = ("latin-1", "cp1252", "iso8859_14")


def _repair_pair(m: re.Match[str]) -> str:
    lead, cont = m.group(0)[0], m.group(0)[1]
    for table in _PAIR_TABLES:
        try:
            byte = cont.encode(table)
        except UnicodeError:
            continue
        if 0x80 <= byte[0] <= 0xBF:  # a UTF-8 continuation byte
            return (lead.encode("latin-1") + byte).decode("utf-8")
    return m.group(0)


def pos_label(p: int | str) -> str:
    n = int(p)
    return "%.1f°%s" % ((n if n <= 1800 else 3600 - n) / 10.0, "E" if n <= 1800 else "W")


def tuner_letter(slot: int) -> str:
    return chr(ord("A") + slot)


class Job(object):
    _next = 1

    def __init__(self, kind: str, params: Json) -> None:
        self.id = Job._next
        Job._next += 1
        self.kind = kind
        self.params = params
        self.state = "running"  # running, done, error, cancelled
        self.progress = 0.0
        self.message = ""
        self.log: list[str] = []
        self.result: Json = {}
        self.started = time.time()
        self.finished: float | None = None

    def add(self, line: str) -> None:
        self.log.append(time.strftime("%H:%M:%S ") + line)
        del self.log[:-LOG_LINES]
        self.message = line
        log("job %d: %s" % (self.id, line))

    def end(self, state: str, message: str | None = None) -> None:
        self.state = state
        self.finished = time.time()
        if state == "done":
            self.progress = 100.0
        if message:
            self.add(message)

    def to_dict(self, with_log: bool = True) -> Json:
        d: Json = {"id": self.id, "kind": self.kind, "params": self.params, "state": self.state,
             "progress": round(self.progress, 1), "message": self.message, "result": self.result,
             "started": self.started, "finished": self.finished}
        if with_log:
            d["log"] = self.log
        return d


class Busy(Exception):
    pass


class Controller(object):
    def __init__(self, session: Session) -> None:
        self.session = session
        self.job: Job | None = None
        self.active_streams = 0  # browser streams relayed by watch.py
        self.signal: Any = None  # the signal log (signallog.SignalLog), once started
        self.last_detect: dict[str, Json] | None = None  # {slot: proposal}
        self._old_service: Any = None  # an eServiceReference
        self._service_stopped = False
        # detect state
        self._container: Any = None  # eConsoleAppContainer running worker.py
        self._raw: Any = None  # the raw channel and frontend of the tuner being probed
        self._fe: Any = None
        self._queue: list[int] = []
        self._slot = 0
        self._nslots = 0
        self._ports = list(PORTS)
        self._buf = b""
        self._retry_timer = eTimer()
        self._retry_timer.callback.append(self._detect_open)
        # restoring live TV is deferred: from inside a scan/tuner callback the tuner is still held
        self._restore_timer = eTimer()
        self._restore_timer.callback.append(self._restore_now)
        self._tries = 0
        # scan state
        self._scan: Any = None  # the running eComponentScan
        self._scan_timer = eTimer()  # the next satellite: not from the last one's callback, which still holds the tuner
        self._scan_timer.callback.append(self._scan_start)
        self._scan_tries = 0
        self._scan_list: list[Any] = []  # the transponders to start from
        self._passes: list[tuple[int, int]] = []  # (tuner slot, orbital position)
        self._pass_index = 0
        self._pass_found = 0
        self._pass_names: list[str] = []
        self._flags = 0
        self._found_total = 0

    def current_job(self) -> Job:
        """The current (or last) job, where there has to be one: in a job's own callbacks, or after
        busy() returned True."""
        if self.job is None:
            raise RuntimeError("No job")
        return self.job

    # ------------------------------------------------------------ info

    def satellites(self) -> list[Json]:
        return [{"orbital": int(s[0]), "name": s[1], "label": pos_label(s[0])} for s in nimmanager.satList]

    def sat_name(self, pos: int | str) -> str:
        for s in nimmanager.satList:
            if int(s[0]) == int(pos):
                return str(s[1])
        return pos_label(pos)

    def dvbs_slots(self) -> list[int]:
        return [int(s.slot) for s in nimmanager.nim_slots if s.isCompatible("DVB-S")]

    def _nimconf(self, slot: int) -> Any:
        nim = config.Nims[slot]
        return getattr(nim, "dvbs", nim)

    def tuners(self) -> list[Json]:
        out = []
        for s in nimmanager.nim_slots:
            t: Json = {"slot": s.slot, "name": "Tuner %s" % tuner_letter(s.slot),
                 "description": getattr(s, "description", ""), "dvbs": s.isCompatible("DVB-S")}
            if t["dvbs"]:
                c = self._nimconf(s.slot)
                t["configMode"] = c.configMode.value
                if c.configMode.value == "simple":
                    t["diseqcMode"] = c.diseqcMode.value
                    ports = {}
                    for x in PORTS:
                        v = int(str(getattr(c, "diseqc" + x).value))
                        ports[x] = None if v >= 3600 else {"orbital": v, "name": self.sat_name(v), "label": pos_label(v)}
                    if c.diseqcMode.value == "single":
                        ports = {"A": ports["A"]}
                    t["ports"] = ports
                t["satellites"] = [int(p[0]) for p in nimmanager.getSatListForNim(s.slot)]
            out.append(t)
        return out

    def status(self) -> Json:
        return {"busy": self.busy(), "streams": self.active_streams,
                "job": self.job.to_dict(with_log=False) if self.job else None,
                "tuners": self.tuners(), "has_detect": bool(self.last_detect), "gui_started": STARTED}

    def busy(self) -> bool:
        return bool(self.job and self.job.state == "running")

    # ------------------------------------------------------------ service handling

    def _check_free(self, viewers: bool = True) -> None:
        """Busy if something would be disturbed. viewers: whether somebody watching counts."""
        if self.busy():
            raise Busy("Another job is running: %s" % self.current_job().kind)
        rt = getattr(self.session.nav, "RecordTimer", None)
        if rt and rt.isRecording():
            raise Busy("A recording is in progress")
        if viewers and self.active_streams:
            raise Busy("A channel is being watched in a browser: stop it first")
        if self.signal is not None and self.signal.probing:
            raise Busy("The dish signal is being measured (a few seconds): try again shortly")

    def _stop_service(self) -> None:
        self._restore_timer.stop()
        if not self._service_stopped:
            self._old_service = self.session.nav.getCurrentlyPlayingServiceOrGroup()
            self.session.nav.stopService()
            self._service_stopped = True

    def _restore_service(self) -> None:
        if self._service_stopped:
            self._restore_timer.start(800, True)

    def _restore_now(self) -> None:
        if self._service_stopped and not self.busy():
            self._service_stopped = False
            if self._old_service:
                log("restoring live service %s" % self._old_service.toString())
                self.session.nav.playService(self._old_service)

    # ------------------------------------------------------------ detection

    def start_detect(self, slots: Iterable[int | str] | None = None, apply: bool = False,
                     ports: Iterable[str] | None = None) -> Job:
        self._check_free()
        all_slots = self.dvbs_slots()
        chosen = [int(s) for s in (slots if slots is not None else all_slots)]
        bad = [s for s in chosen if s not in all_slots]
        if bad or not chosen:
            raise ValueError("Not a satellite tuner: %s" % bad if bad else "No tuner selected")
        port_list = [str(p).upper() for p in (ports or PORTS)]
        if any(p not in PORTS for p in port_list):
            raise ValueError("Ports must be among A, B, C, D")
        if len(port_list) < 4 and apply:
            raise ValueError("Apply needs all four ports detected")
        self._ports = port_list
        job = self.job = Job("detect", {"tuners": chosen, "apply": bool(apply), "ports": port_list})
        job.result = {"tuners": {}}
        self._queue = list(chosen)
        self._nslots = len(chosen)
        self._stop_service()
        job.add("Detecting dishes on %s" % ", ".join("Tuner %s" % tuner_letter(s) for s in chosen))
        self._detect_next()
        return job

    def _detect_next(self) -> None:
        job = self.current_job()
        if job.state != "running" or not self._queue:
            self._detect_finish()
            return
        self._slot = self._queue.pop(0)
        self._tries = 0
        self._buf = b""
        job.result["tuners"][str(self._slot)] = {"ports": {}}
        self._detect_open()

    def _detect_open(self) -> None:
        job = self.current_job()
        self._retry_timer.stop()
        slot = self._slot
        res_mgr = eDVBResourceManager.getInstance()
        raw = res_mgr.allocateRawChannel(slot) if res_mgr else None
        if isinstance(raw, tuple):
            raw = raw[-1]
        fe = None
        if raw:
            fe = raw.getFrontend()
            if isinstance(fe, tuple):
                fe = fe[-1]
        if not fe:
            self._raw = None
            self._tries += 1
            if self._tries < 8:
                self._retry_timer.start(500, True)
                return
            job.add("Tuner %s is busy (streaming or recording?), skipped" % tuner_letter(slot))
            job.result["tuners"][str(slot)]["error"] = "tuner busy"
            self._detect_next()
            return
        self._raw, self._fe = raw, fe
        rc = fe.closeFrontend()
        if rc not in (0, None):
            rc = fe.closeFrontend(True)
        if rc not in (0, None):
            job.add("Could not release Tuner %s from Enigma2 (%s), skipped" % (tuner_letter(slot), rc))
            job.result["tuners"][str(slot)]["error"] = "frontend in use"
            self._release_frontend()
            self._detect_next()
            return
        jobfile = "/tmp/boxdeck-job%d.json" % slot
        first: list[int] = []
        try:
            c = self._nimconf(slot)
            if c.configMode.value == "simple":
                first = [int(str(getattr(c, "diseqc" + x).value)) for x in PORTS]
                first = [p for p in first if p < 3600]
        except Exception:
            pass
        with open(jobfile, "w") as f:
            json.dump({"frontend": slot, "adapter": 0, "demux": 4, "first": first, "ports": self._ports}, f)
        self._container = eConsoleAppContainer()
        self._container.dataAvail.append(self._detect_data)
        self._container.appClosed.append(self._detect_closed)
        job.add("Tuner %s: probing ports %s" % (tuner_letter(slot), ", ".join(self._ports)))
        self._container.execute("python3 %s %s" % (WORKER, jobfile))

    def _detect_data(self, data: bytes | str) -> None:
        if isinstance(data, str):
            data = data.encode("utf-8", "replace")
        self._buf += data
        while b"\n" in self._buf:
            line, self._buf = self._buf.split(b"\n", 1)
            try:
                ev = json.loads(line.decode("utf-8", "replace"))
            except ValueError:
                continue
            self._detect_event(ev)

    def _detect_event(self, ev: Json) -> None:
        """One line of worker.py's output (see emit() there)."""
        job = self.current_job()
        slot = self._slot
        tres = job.result["tuners"][str(slot)]
        kind = ev.get("event")
        done_slots = self._nslots - len(self._queue) - 1
        if kind == "probe":
            frac = (ev["port_index"] + float(ev["i"]) / ev["n"]) / ev["ports"]
            job.progress = 100.0 * (done_slots + frac) / self._nslots
            job.message = "Tuner %s port %s: trying %s %d%s (%d/%d)" % (
                tuner_letter(slot), ev["port"], pos_label(ev["sat"]), ev["freq"], ev["pol"], ev["i"], ev["n"])
        elif kind == "confirm":
            job.message = "Tuner %s port %s: confirming %s" % (tuner_letter(slot), ev["port"], pos_label(ev["sat"]))
        elif kind == "port":
            found = ev.get("found")
            tres["ports"][ev["port"]] = found
            if found and found.get("orbital") is not None:
                extra = ", ".join("%s %d/%d" % (pos_label(c["orbital"]), c["hits"], c["tried"]) for c in found.get("candidates", [])
                                  if c["orbital"] == found["orbital"] or c.get("confirmed"))
                job.add("Tuner %s port %s: %s (%s) - %s" % (
                    tuner_letter(slot), ev["port"], pos_label(found["orbital"]), found.get("name", ""), extra or "no confirmation"))
            elif found:
                job.add("Tuner %s port %s: signal but satellite not confirmed (network %s, announces %s)" % (
                    tuner_letter(slot), ev["port"], found.get("network") or found.get("onid"),
                    pos_label(found["nit_orbital"]) if found.get("nit_orbital") is not None else "no position"))
            else:
                job.add("Tuner %s port %s: nothing found" % (tuner_letter(slot), ev["port"]))
        elif kind == "note":
            job.add("Tuner %s: %s" % (tuner_letter(slot), ev.get("msg")))
        elif kind == "error":
            tres["error"] = ev.get("msg")
            job.add("Tuner %s: error %s" % (tuner_letter(slot), ev.get("msg")))

    def _release_frontend(self) -> None:
        if self._fe:
            try:
                self._fe.reopenFrontend()
            except Exception as e:
                log("reopenFrontend: %s" % e)
        self._fe = None
        self._raw = None

    def _detect_closed(self, retval: int | None) -> None:
        if self._container is None:
            return  # already handled (cancel runs this itself, appClosed may follow)
        job = self.current_job()
        if self._buf:
            self._detect_data(b"\n")
        self._container = None
        self._release_frontend()
        tres = job.result["tuners"][str(self._slot)]
        if retval and "error" not in tres and job.state == "running":
            tres["error"] = "worker exited with %s" % retval
        if len(self._ports) == 4:
            tres["proposal"] = self._proposal(tres.get("ports", {}))
        self._detect_next()

    def _proposal(self, ports: Json) -> Json:
        """The tuner setup for what detection found: {port letter: worker result or None}."""
        known = set(int(s[0]) for s in nimmanager.satList)
        found: dict[str, int | None] = {}
        warnings = []
        for x in PORTS:
            r = ports.get(x)
            o = r.get("orbital") if r else None
            if o is not None and int(o) not in known:
                warnings.append("Port %s: %s is not in this receiver's satellite list" % (x, pos_label(o)))
                o = None
            found[x] = int(o) if o is not None else None
        sats = [o for o in found.values() if o is not None]
        p: Json
        if not sats:
            p = {"configMode": "nothing"}
        elif len(sats) == 4 and len(set(sats)) == 1:
            p = {"configMode": "simple", "diseqcMode": "single", "diseqcA": sats[0]}
        else:
            p = {"configMode": "simple", "diseqcMode": "diseqc_a_b_c_d"}
            seen = set()
            for x in PORTS:
                o = found[x]
                if o is not None and o in seen:
                    warnings.append("Port %s: %s already on an earlier port, left empty" % (x, pos_label(o)))
                    o = None
                if o is not None:
                    seen.add(o)
                p["diseqc" + x] = o if o is not None else NOTHING
        p["summary"] = self.describe(p)
        if warnings:
            p["warnings"] = warnings
        return p

    @staticmethod
    def mode_label(config_mode: str | None, diseqc_mode: str | None = None) -> str:
        if config_mode == "nothing":
            return "not connected"
        if config_mode != "simple":
            return str(config_mode)
        labels = {"single": "single LNB", "toneburst_a_b": "toneburst A/B", "diseqc_a_b": "DiSEqC A/B",
                  "diseqc_a_b_c_d": "DiSEqC A/B/C/D", "positioner": "motor"}
        return labels.get(str(diseqc_mode), str(diseqc_mode))

    def describe(self, p: Json) -> str:
        if p.get("configMode") == "nothing":
            return "not connected"
        if p.get("diseqcMode") == "single":
            return "single LNB: %s" % pos_label(p["diseqcA"])
        parts = ["%s=%s" % (x, pos_label(p["diseqc" + x])) for x in PORTS if int(p.get("diseqc" + x, NOTHING)) < 3600]
        return "DiSEqC A/B/C/D: %s" % ", ".join(parts)

    def _detect_finish(self) -> None:
        job = self.current_job()
        if job.state == "running":
            found = {slot: tres["proposal"] for slot, tres in job.result["tuners"].items()
                     if "proposal" in tres and "error" not in tres}
            if found:  # a partial (single-port) detection keeps the previous proposal
                self.last_detect = found
            if job.params.get("apply") and self.last_detect:
                try:
                    job.result["applied"] = self.apply(self.last_detect)
                    job.add("Applied: " + "; ".join("Tuner %s %s" % (tuner_letter(int(s)), p["summary"]) for s, p in self.last_detect.items()))
                except Exception as e:
                    job.end("error", "Apply failed: %s" % e)
            if job.state == "running":
                job.end("done", "Detection finished")
        self._restore_service()

    # ------------------------------------------------------------ apply

    def backup_settings(self) -> str:
        if not os.path.isdir(BACKUP_DIR):
            os.makedirs(BACKUP_DIR)
        dst = os.path.join(BACKUP_DIR, "settings." + time.strftime("%Y%m%d-%H%M%S"))
        shutil.copy2(os.path.join(E2DIR, "settings"), dst)
        return dst

    def apply(self, proposals: dict[str, Json] | None = None) -> Json:
        """Set the tuners up: {tuner slot: setup}, as detection proposes it; None: the last detection."""
        if self.busy() and self.current_job().kind != "detect":
            raise Busy("Another job is running: %s" % self.current_job().kind)
        proposals = proposals or self.last_detect
        if not proposals:
            raise ValueError("Nothing to apply: run a detection first or pass a setup")
        known = set(int(s[0]) for s in nimmanager.satList)
        dvbs = self.dvbs_slots()
        clean: dict[int, Json] = {}
        for key, p in proposals.items():
            slot = int(key)
            if slot not in dvbs:
                raise ValueError("Tuner %s is not a satellite tuner" % tuner_letter(slot))
            mode = p.get("configMode")
            if mode == "nothing":
                clean[slot] = {"configMode": "nothing"}
                continue
            if mode != "simple" or p.get("diseqcMode") not in ("single", "diseqc_a_b_c_d"):
                raise ValueError("Tuner %s: unsupported setup %s" % (tuner_letter(slot), p))
            q: Json = {"configMode": "simple", "diseqcMode": p["diseqcMode"]}
            for x in PORTS:
                v = int(p.get("diseqc" + x, NOTHING))
                if v != NOTHING and v not in known:
                    raise ValueError("Tuner %s port %s: unknown satellite %s" % (tuner_letter(slot), x, v))
                q["diseqc" + x] = v
            clean[slot] = q
        backup = self.backup_settings()
        for slot, q in clean.items():
            c = self._nimconf(slot)
            c.configMode.value = q["configMode"]
            if q["configMode"] == "simple":
                c.diseqcMode.value = q["diseqcMode"]
                for x in PORTS:
                    getattr(c, "diseqc" + x).value = "%d" % q["diseqc" + x]
            config.Nims[slot].save()
        configfile.save()
        nimmanager.sec.update()
        log("applied %s (backup %s)" % (clean, backup))
        return {"backup": backup, "tuners": {str(s): dict(q, summary=self.describe(q)) for s, q in clean.items()}}

    # ------------------------------------------------------------ scan

    def start_scan(self, slot: int | str | None = None, positions: Iterable[int | str] | None = None,
                   network: bool = True, clear: bool = False, onlyfree: bool = False) -> Job:
        self._check_free()
        dvbs = self.dvbs_slots()
        configured: dict[int, int] = {}  # {orbital position: first tuner slot set up for it}
        for s in dvbs:
            for p in nimmanager.getSatListForNim(s):
                configured.setdefault(int(p[0]), s)
        wanted: list[int]
        if positions:
            wanted = [int(p) for p in positions]
        elif slot is not None:
            wanted = [int(p[0]) for p in nimmanager.getSatListForNim(int(slot))]
        else:
            wanted = sorted(configured)
        if not wanted:
            raise ValueError("No satellites configured: run detection first")
        passes = []
        for pos in wanted:
            tuner = int(slot) if slot is not None else configured.get(pos)
            if tuner is None or pos not in [int(p[0]) for p in nimmanager.getSatListForNim(tuner)]:
                raise ValueError("%s is not configured on %s" % (pos_label(pos), "Tuner %s" % tuner_letter(tuner) if tuner is not None else "any tuner"))
            passes.append((tuner, pos))
        flags = 0
        if network:
            flags |= eComponentScan.scanNetworkSearch
        if clear:
            flags |= eComponentScan.scanRemoveServices | eComponentScan.scanDontRemoveUnscanned
            if hasattr(eComponentScan, "scanDontRemoveFeeds"):
                flags |= eComponentScan.scanDontRemoveFeeds
        if onlyfree:
            flags |= eComponentScan.scanOnlyFree
        job = self.job = Job("scan", {"passes": [{"tuner": s, "orbital": p, "label": pos_label(p)} for s, p in passes],
                                      "network": bool(network), "clear": bool(clear), "onlyfree": bool(onlyfree)})
        job.result = {"passes": [], "services": 0}
        self._passes = passes
        self._pass_index = 0
        self._flags = flags
        self._found_total = 0
        self._stop_service()
        self._scan_run()
        return job

    def _scan_run(self, wait: int = 0) -> None:
        """Scan the next satellite, after wait milliseconds."""
        from Screens.ScanSetup import getInitialTransponderList
        job = self.current_job()
        slot, pos = self._passes[self._pass_index]
        tlist: list[Any] = []
        getInitialTransponderList(tlist, pos)
        self._pass_found = 0
        self._pass_names = []
        job.add("Scanning %s (%s) on Tuner %s: %d transponders%s" % (
            pos_label(pos), self.sat_name(pos), tuner_letter(slot), len(tlist), ", network search" if self._flags & eComponentScan.scanNetworkSearch else ""))
        self._scan_list, self._scan_tries = tlist, 0
        if wait:
            self._scan_timer.start(wait, True)
        else:
            self._scan_start()

    def _scan_start(self) -> None:
        self._scan_timer.stop()
        if not self.busy():
            return
        slot, pos = self._passes[self._pass_index]
        scan = eComponentScan()
        scan.newService.get().append(self._scan_new)
        scan.statusChanged.get().append(self._scan_status)
        for tp in self._scan_list:
            scan.addInitial(tp)
        self._scan = scan
        if scan.start(slot, self._flags, 0):
            self._scan_detach()
            self._scan_tries += 1
            if self._scan_tries < 10:  # the tuner may not be free yet
                self._scan_timer.start(500, True)
                return
            self._scan_failed("The scan of %s failed to start" % pos_label(pos))

    def _scan_failed(self, why: str) -> None:
        self._save_services()  # what the satellites before it gave
        self.current_job().end("error", why)
        self._restore_service()

    @staticmethod
    def _save_services() -> None:
        try:
            eDVBDB.getInstance().saveServicelist()
        except Exception as e:
            log("saveServicelist: %s" % e)

    def _scan_new(self) -> None:
        self._pass_found += 1
        try:
            name = self._scan.getLastServiceName()
            if name and len(self._pass_names) < 2000:
                self._pass_names.append(name)
        except Exception:
            pass

    def _scan_detach(self) -> None:
        if self._scan:
            for sig, cb in ((self._scan.newService, self._scan_new), (self._scan.statusChanged, self._scan_status)):
                try:
                    sig.get().remove(cb)
                except ValueError:
                    pass
        self._scan = None

    def _scan_status(self) -> None:
        scan, job = self._scan, self.job
        if not scan or not job or job.kind != "scan":
            return
        n = len(self._passes)
        slot, pos = self._passes[self._pass_index]
        if scan.isDone():
            if scan.getError():
                self._scan_detach()
                self._scan_failed("Scan of %s failed (error %s)" % (pos_label(pos), scan.getError()))
                return
            found = scan.getNumServices() if hasattr(scan, "getNumServices") else self._pass_found
            self._scan_detach()
            self._found_total += found
            job.result["passes"].append({"tuner": slot, "orbital": pos, "label": pos_label(pos),
                                         "services": found, "names": self._pass_names[:500]})
            job.result["services"] = self._found_total
            job.add("%s: %d services found" % (pos_label(pos), found))
            self._pass_index += 1
            if self._pass_index < n:
                self._scan_run(wait=500)
                return
            self._save_services()
            job.end("done", "Scan finished: %d services" % self._found_total)
            self._restore_service()
            return
        progress = scan.getProgress()
        job.progress = (self._pass_index + progress / 100.0) * 100.0 / n
        job.message = "Scanning %s: %d%%, %d services" % (pos_label(pos), progress, self._pass_found)

    # ------------------------------------------------------------ cancel

    def cancel(self) -> bool:
        job = self.job
        if job is None or job.state != "running":
            return False
        if job.kind == "softcam":  # not stopped halfway (that could leave no softcam): goes back instead
            from . import softcam
            return softcam.abort()
        if job.kind == "images":  # until the first change; not halfway through one
            from . import images
            return images.abort()
        if job.kind == "plugins":  # removing packages is not stopped halfway
            return False
        job.end("cancelled", "Cancelled")
        if job.kind == "detect":
            self._queue = []
            self._retry_timer.stop()
            if self._container:
                try:
                    self._container.appClosed.remove(self._detect_closed)
                    self._container.dataAvail.remove(self._detect_data)
                except ValueError:
                    pass
                try:
                    self._container.kill()
                except Exception as e:
                    log("kill worker: %s" % e)
                # kill() does not always emit appClosed: hand the tuner back and restore TV here
                self._detect_closed(-1)
            else:
                self._release_frontend()
                self._restore_service()
        elif job.kind == "scan":
            self._scan_timer.stop()
            self._scan_detach()  # dropping the eComponentScan stops it
            self._restore_service()
        return True

    # ------------------------------------------------------------ favourites

    def _load_services(self) -> dict[ServiceKey, str]:
        """{(sid, tsid, onid, ns): name} from the channel database on disk."""
        try:
            eDVBDB.getInstance().saveServicelist()
        except Exception:
            pass
        services: dict[ServiceKey, str] = {}
        l5 = os.path.join(E2DIR, "lamedb5")
        if os.path.exists(l5):
            for line in _read_lines(l5):
                if line.startswith("s:"):
                    head, _, rest = line[2:].partition(",")
                    f = head.split(":")
                    try:
                        key = (int(f[0], 16), int(f[2], 16), int(f[3], 16), int(f[1], 16))
                    except (IndexError, ValueError):
                        continue
                    name = rest.split('"')[1] if rest.count('"') >= 2 else ""
                    services[key] = name
            return services
        lines = _read_lines(os.path.join(E2DIR, "lamedb"))
        try:
            i = lines.index("services") + 1
        except ValueError:
            return services
        while i + 1 < len(lines) and lines[i] != "end":
            f = lines[i].split(":")
            try:
                services[(int(f[0], 16), int(f[2], 16), int(f[3], 16), int(f[1], 16))] = lines[i + 1]
            except (IndexError, ValueError):
                pass
            i += 3
        return services

    def _bouquet_files(self) -> list[str]:
        files: list[str] = []
        for top in ("bouquets.tv", "bouquets.radio"):
            path = os.path.join(E2DIR, top)
            if not os.path.exists(path):
                continue
            for line in _read_lines(path):
                if 'FROM BOUQUET "' in line:
                    name = line.split('FROM BOUQUET "', 1)[1].split('"', 1)[0]
                    if name not in files and os.path.exists(os.path.join(E2DIR, name)):
                        files.append(name)
        return files

    @staticmethod
    def _classify(ref: str) -> tuple[str, ServiceKey | None]:
        """(kind, key) of a service reference: kind is dvb, iptv, marker, bouquet or other; key is
        set for dvb only."""
        f = ref.split(":")
        if len(f) < 10:
            return "other", None
        try:
            rtype, flags = int(f[0]), int(f[1])
        except ValueError:
            return "other", None
        path = ":".join(f[10:]).strip()
        if flags & 64:
            return "marker", None
        if flags & 7 == 7 or "FROM BOUQUET" in ref:
            return "bouquet", None
        if rtype != 1 or (path and path != ""):
            return "iptv", None
        try:
            return "dvb", (int(f[3], 16), int(f[4], 16), int(f[5], 16), int(f[6], 16))
        except ValueError:
            return "other", None

    def _parse_bouquet(self, name: str) -> tuple[str, list[str], list[BouquetEntry]]:
        """(title, the file's lines, its channel entries) of a favourites list file."""
        lines = _read_lines(os.path.join(E2DIR, name))
        title, entries = name, []
        for i, line in enumerate(lines):
            if line.startswith("#NAME "):
                title = line[6:].strip()
            elif line.startswith("#SERVICE "):
                ref = line[9:].strip()
                desc = lines[i + 1][13:].strip() if i + 1 < len(lines) and lines[i + 1].startswith("#DESCRIPTION ") else ""
                entries.append((i, ref, desc))
        return title, lines, entries

    @staticmethod
    def numbered_apart() -> bool:
        """Whether each list's numbers start at 1 (the "alternative numbering" setting)."""
        try:
            return bool(config.usage.alternative_number_mode.value)
        except AttributeError:
            return False

    def channel_numbers(self) -> dict[str, dict[int, int]]:
        """{list file: {line index of an entry: its number}}, as the receiver numbers the TV lists: on from one
        list to the next, every channel counting (those no longer broadcast too), the titles between them not.
        With the "alternative numbering" setting, each list starts at 1."""
        alone = self.numbered_apart()
        out: dict[str, dict[int, int]] = {}
        last = 0

        def walk(name: str) -> None:
            nonlocal last
            if name in out or not os.path.exists(os.path.join(E2DIR, name)):
                return
            numbers = out[name] = {}
            if alone:
                last = 0
            for i, ref, _ in self._parse_bouquet(name)[2]:
                if 'FROM BOUQUET "' in ref:
                    walk(ref.split('FROM BOUQUET "', 1)[1].split('"', 1)[0])
                    continue
                flags = ref.split(":")[1:2]
                n = int(flags[0]) if flags and flags[0].isdigit() else 0
                if n & 64 and not n & 256 or n & 7 == 7:  # a title (256: a numbered one), a folder
                    continue
                last += 1
                numbers[i] = last
        walk("bouquets.tv")
        return out

    def _configured_positions(self) -> set[int]:
        pos: set[int] = set()
        for s in self.dvbs_slots():
            pos.update(int(p[0]) for p in nimmanager.getSatListForNim(s))
        return pos

    @staticmethod
    def _sat_of(key: ServiceKey) -> int | None:
        """Orbital position encoded in a DVB-S namespace, or None for cable/terrestrial."""
        top = (key[3] >> 16) & 0xFFFF
        return top if top < 3600 else None

    @staticmethod
    def _source_of(key: ServiceKey) -> str:
        """Where a broadcast channel comes from, as docs/PROTOCOL.md names it."""
        return {0xFFFF: "cable", 0xEEEE: "antenna"}.get((key[3] >> 16) & 0xFFFF, "satellite")

    def _missing_kind(self, key: ServiceKey, configured: set[int]) -> str:
        """'dead' if the channel should be on a satellite we receive, else 'elsewhere'."""
        sat = self._sat_of(key)
        return "dead" if sat is not None and sat in configured else "elsewhere"

    def favourites(self) -> Json:
        services = self._load_services()
        configured = self._configured_positions()
        out = []
        for name in self._bouquet_files():
            title, _, entries = self._parse_bouquet(name)
            ok, iptv = 0, 0
            dead: list[Json] = []
            elsewhere: dict[str, int] = {}  # {satellite: channels}
            for _, ref, desc in entries:
                kind, key = self._classify(ref)
                if key is not None:  # dvb
                    if key in services:
                        ok += 1
                    elif self._missing_kind(key, configured) == "dead":
                        dead.append({"ref": ref, "name": desc})
                    else:
                        sat = self._sat_of(key)
                        label = pos_label(sat) if sat is not None else "cable/terrestrial"
                        elsewhere[label] = elsewhere.get(label, 0) + 1
                elif kind == "iptv":
                    iptv += 1
            out.append({"file": name, "name": title.replace("::", "").strip(" |:") or name, "playable": ok,
                        "dead": len(dead), "dead_entries": dead, "elsewhere": sum(elsewhere.values()),
                        "elsewhere_satellites": elsewhere, "iptv": iptv})
        return {"bouquets": out, "services_in_db": len(services),
                "satellites_received": sorted(pos_label(p) for p in configured)}

    def clean_favourites(self, files: list[str]) -> Json:
        if self.busy() and self.current_job().kind == "scan":
            raise Busy("A scan is running")
        services = self._load_services()
        configured = self._configured_positions()
        valid = set(self._bouquet_files())
        result: list[Json] = []
        for name in files:
            if name not in valid or "/" in name:
                raise ValueError("Unknown favourites file: %s" % name)
            _, lines, entries = self._parse_bouquet(name)
            drop: set[int] = set()  # line indexes
            for i, ref, _ in entries:
                _, key = self._classify(ref)
                if key is not None and key not in services and self._missing_kind(key, configured) == "dead":
                    drop.add(i)
                    if i + 1 < len(lines) and lines[i + 1].startswith("#DESCRIPTION "):
                        drop.add(i + 1)
            if not drop:
                result.append({"file": name, "removed": 0})
                continue
            if not os.path.isdir(BACKUP_DIR):
                os.makedirs(BACKUP_DIR)
            backup = os.path.join(BACKUP_DIR, "%s.%s" % (name, time.strftime("%Y%m%d-%H%M%S")))
            shutil.copy2(os.path.join(E2DIR, name), backup)
            kept = [l for i, l in enumerate(lines) if i not in drop]
            tmp = os.path.join(E2DIR, name + ".tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                f.write("\n".join(kept))
            os.rename(tmp, os.path.join(E2DIR, name))
            result.append({"file": name, "removed": len([i for i in drop if lines[i].startswith("#SERVICE")]), "backup": backup})
        eDVBDB.getInstance().reloadBouquets()
        return {"files": result}


_controller: Controller | None = None


def get_controller(session: Session = None) -> Controller | None:
    """The controller; created on the first call with the session (at Enigma2 start), None before."""
    global _controller
    if _controller is None and session is not None:
        _controller = Controller(session)
    return _controller


def controller() -> Controller:
    """The controller, where it has to exist: in code that only runs once the plugin has started."""
    if _controller is None:
        raise RuntimeError("Plugin not started yet")
    return _controller
