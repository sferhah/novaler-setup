"""Watch live channels in the browser: channel lists from the favourites lists, now/next from
the EPG cache, and a relay for the receiver's hardware-transcoded stream (port 8001), so the
page's player can read it from the same origin as the page."""
from __future__ import annotations
import os
import re
import socket
import time
from typing import Any, TypedDict
from urllib.parse import quote

from enigma import eEPGCache, eServiceCenter, eServiceReference
from Components.config import config
from twisted.internet import protocol, reactor

from . import auth, core, i18n, iptv, watchlog
from .core import Json, Later, controller, fix_mojibake, log, pos_label

STREAM_PORT = 8001
EpgEvent = tuple[int, int, str]  # (begin, duration in seconds, title)
Request = Any  # a twisted.web request (Twisted has no type information on this PC)


class Preset(TypedDict):
    label: str
    bitrate: int
    width: int
    height: int


# Encoder presets (H.264 + AAC, which browsers play). Values as the Enigma2 stream server expects.
QUALITIES: dict[str, Preset] = {
    "hd": {"label": "HD 720p", "bitrate": 2500000, "width": 1280, "height": 720},
    "sd": {"label": "SD 576p", "bitrate": 1200000, "width": 1024, "height": 576},
    "low": {"label": "Low 360p", "bitrate": 600000, "width": 640, "height": 360},
}
ZAP_WAIT = 0.5  # seconds after switching channel before looking whether the tuner has locked
LOCK_STEP, LOCK_STEPS = 0.25, 8  # then how often, and how many times; without a lock, the channel is played again
LEAVE_STEP, LEAVE_STEPS = 0.25, 8  # how often, and how many times, to look whether the previous stream has ended
PREBUFFER = 96 * 1024  # bytes of encoder output that prove there is a picture
LOOK_AGAIN = 1024 * 1024  # bytes after which the log looks again at a stream that began encrypted, or without saying what it holds
NO_PICTURE_TIMEOUT = 8.0  # seconds without that much output before giving up
APART_TIMEOUT = 5.0  # the same for a stream beside the TV's channel, before switching the TV to it after all


def _epg_lookup(refs: list[str], which: int) -> dict[str, EpgEvent]:
    """{ref: (begin, duration, title)} for 'now' (0) or 'next' (1)."""
    known = iptv.epg_refs(refs)  # what the EPG calls them: IPTV entries can share one
    wanted = list(dict.fromkeys(known.values()))
    if not wanted:
        return {}
    epg = eEPGCache.getInstance()
    query: list[Any] = ["RBDT"] + [(r, which, -1) for r in wanted]
    out: dict[str, EpgEvent] = {}
    try:
        for row in epg.lookupEvent(query) or []:
            if row and row[0] and row[3]:
                out[row[0]] = (row[1], row[2], fix_mojibake(row[3]))
    except Exception as e:
        log("EPG lookup: %s" % e)
    return {r: out[k] for r, k in known.items() if k in out}


def bouquets() -> Json:
    """Favourites lists with at least one channel to watch: in the channel list, or IPTV. numbers: the first and the
    last of its channels' numbers, so a number typed is found without reading every list; None when each list has its own."""
    ctl = controller()
    services = ctl._load_services()
    out = []
    numbered = {} if ctl.numbered_apart() else ctl.channel_numbers()
    for name in ctl._bouquet_files():
        if not name.endswith(".tv"):
            continue
        title, _, entries = ctl._parse_bouquet(name)
        kinds = [(i, ref, *ctl._classify(ref)) for i, ref, _ in entries]
        web = [i for i, ref, kind, _ in kinds if kind == "iptv" and iptv.id_of(ref)]
        aired = [(i, ctl._source_of(key)) for i, _, _, key in kinds if key is not None and key in services]
        lines = web + [i for i, _ in aired]
        if lines:
            mine = numbered.get(name, {})
            numbers = [mine[i] for i in lines if i in mine]
            sources = [s for _, s in aired]
            out.append({"file": name, "name": title.replace("::", "").strip(" |:") or name, "channels": len(lines), "iptv": len(web),
                        "icon": max(("satellite", "cable", "antenna"), key=sources.count) if sources else "web",  # most of them
                        "numbers": [min(numbers), max(numbers)] if numbers else None})
    return {"bouquets": out}


def _logo(ref: str, name: str, files: set[str]) -> str | None:
    """Its address here, as for its stream."""
    from . import export
    found = export._picon(ref, name, files)
    return "picon/" + quote(found) if found else None


def channels(bouquet: str, qualities: list[str] | None = None) -> Json:
    """qualities: those a user may choose from, None for all. An app only shows and opens what is said here (docs/PROTOCOL.md):
    it doesn't look at the reference to know where a channel comes from."""
    from . import export
    ctl = controller()
    if bouquet not in ctl._bouquet_files():
        raise ValueError("Unknown favourites list: %s" % bouquet)
    services = ctl._load_services()
    _, _, entries = ctl._parse_bouquet(bouquet)
    numbers = ctl.channel_numbers().get(bouquet, {})
    logos = export._picon_files()
    of = ["raw", *QUALITIES] if qualities is None else qualities
    items: list[Json] = []
    for i, ref, desc in entries:
        kind, key = ctl._classify(ref)
        if kind == "marker":
            items.append({"type": "section", "name": desc or ref.split(":")[-1]})
        elif key is not None:  # dvb
            name = services.get(key) or desc or ref
            sat = ctl._sat_of(key)
            items.append({"type": "channel", "ref": ref, "name": name, "available": key in services,
                          "sat": sat, "number": numbers.get(i),
                          "logo": _logo(ref, name, logos)})
            if key in services:
                items[-1].update(icon=ctl._source_of(key), badge=None if sat is None else pos_label(sat), qualities=of,
                                 stream="stream?ref=" + quote(ref, safe=""), kind="ts")
        elif kind == "iptv" and iptv.id_of(ref):  # never its address: it can hold a login
            name = iptv.name_of(ref, desc)
            items.append({"type": "channel", "ref": iptv.PREFIX + iptv.id_of(ref), "name": name,
                          "available": True, "sat": None, "number": numbers.get(i),
                          "icon": "web", "badge": "IPTV", "qualities": [],
                          "stream": "iptv/" + iptv.id_of(ref), "kind": None,  # known only once its server is asked
                          "logo": _logo(ref, name, logos)})  # found here: the page doesn't know its real ref
    refs = [i["ref"] for i in items if i.get("available")]
    now, nxt = _epg_lookup(refs, 0), _epg_lookup(refs, 1)
    for item in items:
        if item.get("ref") in now:
            item["now"] = _event(now[item["ref"]])
        if item.get("ref") in nxt:
            item["next"] = _event(nxt[item["ref"]])
    return {"bouquet": bouquet, "items": items, "time": int(time.time())}


def _event(e: EpgEvent | None) -> Json | None:
    return {"begin": e[0], "duration": e[1], "title": e[2]} if e else None


def epg(ref: str) -> Json:
    ctl = controller()
    now, nxt = _epg_lookup([ref], 0), _epg_lookup([ref], 1)
    _, key = ctl._classify(ref)
    found = iptv.find(ref)
    name = found[1] if found else ctl._load_services().get(key) if key is not None else None
    return {"ref": ref, "name": name, "now": _event(now.get(ref)), "next": _event(nxt.get(ref)), "time": int(time.time())}


# ---------------------------------------------------------------- stream relay


class _Upstream(protocol.Protocol):
    """Reads the stream server's response and writes the body to the browser request."""

    def __init__(self, relay: "Relay") -> None:
        self.relay = relay
        self.head = b""
        self.started = False

    def connectionMade(self) -> None:
        self.transport.write(b"GET " + self.relay.path + b" HTTP/1.0\r\nHost: 127.0.0.1\r\nUser-Agent: BoxDeck\r\n\r\n")
        self.relay.upstream = self.transport
        self.relay.request.registerProducer(self.transport, True)

    def dataReceived(self, data: bytes) -> None:
        if self.relay.upstream is not self.transport:  # given up for another try
            return
        if not self.started:
            self.head += data
            parts = re.split(rb"\r?\n\r?\n", self.head, maxsplit=1)  # the softcam's relay ends its lines with \n alone
            if len(parts) < 2:
                if len(self.head) > 8192:
                    self.transport.loseConnection()
                return
            head, data = parts
            self.head = b""
            status = head.splitlines()[0] if head else b""
            if b" 200" not in status:
                watchlog.step("the stream server answered %s" % status.decode("latin-1"))
                self.relay.refused(status)
                self.transport.loseConnection()
                return
            self.started = True
        if data and not self.relay.closed:
            self.relay.feed(data)

    def connectionLost(self, reason: Any) -> None:
        if self.relay.upstream is self.transport:
            self.relay.upstream_lost()


class _Factory(protocol.ClientFactory):
    def __init__(self, relay: "Relay") -> None:
        self.relay = relay

    def buildProtocol(self, addr: Any) -> _Upstream:
        return _Upstream(self.relay)

    def clientConnectionFailed(self, connector: Any, reason: Any) -> None:
        self.relay.fail(502, "Could not reach the receiver's stream server")


_open: set["Relay"] = set()  # the streams being relayed

GONE_SECONDS = 60
TCP_USER_TIMEOUT = getattr(socket, "TCP_USER_TIMEOUT", 18)  # Linux's


def _notice_gone(request: Request) -> None:
    """Have the system end the connection of a viewer who takes nothing for a minute: one whose VPN or
    network went away says nothing, and the stream would hold the tuner for a quarter of an hour."""
    try:
        request.transport.socket.setsockopt(socket.IPPROTO_TCP, TCP_USER_TIMEOUT, GONE_SECONDS * 1000)
    except Exception as e:
        log("watch: a lost viewer will be noticed late: %s" % e)


def _tuned(nav: Any, ref: str) -> bool:
    """Whether the box really receives the channel. It can be the one "playing" without a tuner: asked
    for while another stream still held the only one, it stays without a signal until played again."""
    from enigma import iFrontendInformation
    cur = nav.getCurrentlyPlayingServiceOrGroup()
    if cur is None or cur.toString() != ref:
        return False
    service = nav.getCurrentService()
    info = service and service.frontendInfo()
    return bool(info and info.getFrontendInfo(iFrontendInformation.lockState))


def _reachable(ref: str) -> bool:
    """Whether a tuner can receive the channel while the TV keeps its own: one is free, or already on
    the same transponder. Enigma2's own answer, which knows the cables, the switches and linked tuners."""
    try:
        service = eServiceReference(ref)
        info = eServiceCenter.getInstance().info(service)
        return bool(info and info.isPlayable(service, eServiceReference()))
    except Exception as e:
        log("watch: can't tell whether a tuner is free: %s" % e)
        return False


# ---- the softcam's stream relay (openATV): it decrypts the channels of this list, which the stream server gives still encrypted

SOFTCAM_LIST = "whitelist_streamrelay"  # in core.E2DIR
SOFTCAM_WAIT = 0.5  # seconds for it to accept a connection; it is on the receiver itself, as a rule


def _ten(ref: str) -> str:
    return ":".join(ref.strip().split(":")[:10]).upper() + ":"


def softcam_relay(ref: str) -> tuple[str, int] | None:
    """Where the channel has to be taken from, if it is on the list and the relay answers; None: the stream server."""
    try:
        with open(os.path.join(core.E2DIR, SOFTCAM_LIST), encoding="utf-8", errors="replace") as f:
            if _ten(ref) not in {_ten(line) for line in f}:
                return None
    except OSError:
        return None
    host, port = "127.0.0.1", 17999
    try:
        where = config.misc.softcam_streamrelay_url.value
        host = ".".join(map(str, where)) if isinstance(where, (list, tuple)) else str(where) or host
        port = int(config.misc.softcam_streamrelay_port.value)
    except (AttributeError, ValueError):
        pass  # an image without these settings
    try:
        socket.create_connection((host, port), SOFTCAM_WAIT).close()
    except OSError as e:
        watchlog.step("the softcam's stream relay doesn't answer (%s): without it" % type(e).__name__)
        return None
    return host, port


class Relay(object):
    def __init__(self, request: Request, ref: str, quality: str) -> None:
        self.request = request
        self.ref = ref
        self.began = time.time()
        self.sent = 0  # bytes, to the browser
        watchlog.step("asked for %s, %s" % (ref, quality))
        if quality == "raw":  # as broadcast, for IPTV apps (browsers can't play its sound)
            self.params = ""
        else:
            q = QUALITIES[quality]
            self.params = "?bitrate=%d?width=%d?height=%d?vcodec=h264?aspectratio=2?interlaced=0" % (q["bitrate"], q["width"], q["height"])
        self.path = b""  # what the stream server is asked for
        self.upstream: Any = None  # the connection to the stream server
        self.closed = False
        self.counted = False
        self.waits = 0  # for the previous stream to end
        self.looks = 0  # for the tuner's lock
        self.apart = False  # streaming while the TV stays on another channel
        self.zap = auth.settings()["zap"]  # "smart": the TV is switched only if needed; "always"; "never"
        self.softcam = False  # taken from the softcam's relay
        self.plain = False  # that gave nothing: not from there any more
        self.broken = False  # the receiver's image failed to switch the TV
        self.asked = 0  # times no tuner was free, for "never"
        # Hold the response until real picture data arrives: a channel the receiver can't
        # unlock gives the encoder nothing, and the browser would otherwise wait forever.
        self.flowing = False
        self.prebuf: list[bytes] = []
        self.prebuf_len = 0
        self.sample: list[bytes] | None = None  # the start of a stream the log looks at again
        self.watchdog: Later | None = None
        request.notifyFinish().addBoth(self._client_gone)
        _notice_gone(request)

    def feed(self, data: bytes) -> None:
        if self.flowing:
            self.sent += len(data)
            self.request.write(data)
            if self.sample is not None:
                self.sample.append(data)
                if self.sent >= LOOK_AGAIN:
                    watchlog.step("now: %s" % watchlog.contents(b"".join(self.sample)[-LOOK_AGAIN // 2:], self.ref))
                    self.sample = None
            return
        self.prebuf.append(data)
        self.prebuf_len += len(data)
        if self.prebuf_len >= PREBUFFER:
            self.flowing = True
            if self.watchdog:
                self.watchdog.cancel()
            data = b"".join(self.prebuf)
            holds = watchlog.contents(data, self.ref)
            watchlog.step("sending after %.1f s: %s" % (time.time() - self.began, holds))
            if watchlog.NO_LIST in holds or "encrypted" in holds:
                self.sample = [data]
            self.sent = len(data)
            self.request.write(data)
            self.prebuf = []

    def _no_picture(self) -> None:
        if not self.flowing and not self.closed:
            if self._switch_after_all() or self._without_softcam():
                return
            watchlog.step("no picture: %d bytes in %d s, %s" % (self.prebuf_len, NO_PICTURE_TIMEOUT, watchlog.contents(b"".join(self.prebuf), self.ref)))
            self.fail(504, "No picture from this channel: it is probably encrypted and the receiver can't unlock it, or the signal is too weak")

    def start(self) -> None:
        ctl = controller()
        if self.closed:
            return
        if ctl.signal is not None and ctl.signal.probing:  # a standby signal reading holds the tuner
            ctl.signal.abort()
            Later(1.5, self.start)
            return
        nav = ctl.session.nav
        tuned = _tuned(nav, self.ref)
        # A browser changing channel can ask for the new one a moment before it leaves the old one,
        # which still holds the tuner: let it end first (another viewer's stream doesn't: go on).
        if not tuned and self.waits < LEAVE_STEPS and any(r.ref != self.ref for r in _open):
            self.waits += 1
            Later(LEAVE_STEP, self.start)
            return
        ctl.active_streams += 1
        self.counted = True
        _open.add(self)
        if tuned:
            self._connect()
        else:
            self._choose()

    def _choose(self) -> None:
        """Beside the TV's channel, or by switching the TV to it."""
        if self.closed:
            return
        nav = controller().session.nav
        cur = nav.getCurrentlyPlayingServiceOrGroup()
        other = cur is None or cur.toString() != self.ref  # else the TV is on it, without a signal
        if other and self.zap != "always" and _reachable(self.ref):
            watchlog.step("a tuner can receive it: the TV isn't switched")
            self.apart = True
            self._connect()
        elif other and self.zap == "never":
            self.asked += 1
            if self.asked <= LEAVE_STEPS:  # a stream that just ended can hold its tuner a moment more
                Later(LEAVE_STEP, self._choose)
            else:
                self.fail(423, "No stream: live TV (or another viewer) is on another frequency, and BoxDeck is set to “Never zap”.")
        else:
            self._switch(nav)

    def _switch(self, nav: Any) -> None:
        watchlog.step("switching, was: %s" % watchlog.playing(nav))
        if self._play(nav):
            Later(ZAP_WAIT, self._await_lock)

    def _switch_after_all(self, why: str = "") -> bool:
        """For a stream beside the TV's channel that gave nothing: once more, the TV switched to it."""
        if not self.apart or self.broken or self.zap == "never" or self.flowing or self.closed:
            return False
        self.apart = False
        watchlog.step("beside the TV's channel: %s" % (why or "no picture"))
        self._give_up_connection()
        self._switch(controller().session.nav)
        return True

    def _without_softcam(self, why: str = "") -> bool:
        """For a channel its softcam's relay gave nothing of: once more, from the stream server as the others."""
        if not self.softcam or self.flowing or self.closed:
            return False
        watchlog.step("from the softcam's stream relay: %s. Without it now" % (why or "no picture"))
        self.plain = True
        self._give_up_connection()
        self._connect()
        return True

    def _give_up_connection(self) -> None:
        """Before another one."""
        self.softcam = False
        if self.watchdog:
            self.watchdog.cancel()
        old, self.upstream = self.upstream, None
        if old is not None:
            self.request.unregisterProducer()
            old.loseConnection()
        self.prebuf, self.prebuf_len = [], 0

    def _play(self, nav: Any) -> bool:
        """False if the image failed to switch the TV (seen on a Zgemma H17 on 2026-12-26): playService runs its own code and
        that of plugins. The channel is then streamed beside the TV's if a tuner can."""
        try:
            cur = nav.getCurrentlyPlayingServiceOrGroup()
            if cur is not None and cur.toString() == self.ref:
                nav.stopService()  # else playing the same channel again does nothing
            nav.playService(eServiceReference(self.ref))
            return True
        except Exception as e:
            watchlog.step("the receiver's image failed to switch: %s" % watchlog.why(e))
        self.broken = True
        if _reachable(self.ref):
            watchlog.step("a tuner can receive it: beside the TV's channel after all")
            self.apart = True
            self._connect()
        else:
            self.fail(502, "The receiver could not stream this channel (no signal or tuner busy).")
        return False

    def _await_lock(self) -> None:
        """The stream only once the tuner has locked. The stream before may have held it a little too
        long for the first try: played once more then, and streamed in the end whatever it says."""
        if self.closed:
            return
        nav = controller().session.nav
        self.looks += 1
        if _tuned(nav, self.ref) or self.looks > 2 * LOCK_STEPS:
            self._connect()
            return
        if self.looks == LOCK_STEPS:
            watchlog.step("no lock yet, switching again: %s" % watchlog.playing(nav))
            if not self._play(nav):
                return
        Later(LOCK_STEP, self._await_lock)

    def _connect(self) -> None:
        if self.closed:
            return
        watchlog.step("asking the stream server, %s" % watchlog.playing(controller().session.nav))
        self.watchdog = Later(APART_TIMEOUT if self.apart and self.zap != "never" else NO_PICTURE_TIMEOUT, self._no_picture)
        host, port = "127.0.0.1", STREAM_PORT
        softcam = None if self.plain else softcam_relay(self.ref)
        self.softcam = softcam is not None
        if softcam:
            watchlog.step("from the softcam's stream relay")
            if self.params:  # the encoder reads it there. Encoded twice: the stream server decodes once, then the reference
                address = quote(quote("http://%s:%d/%s" % (*softcam, _ten(self.ref)), safe="/"), safe="/")
                self.path = ("/%s%s:x%s" % (_ten(self.ref), address, self.params)).encode("utf-8")
            else:
                host, port = softcam
                self.path = ("/" + _ten(self.ref)).encode("utf-8")
        else:
            self.path = ("/" + self.ref + self.params).encode("utf-8")
        reactor.connectTCP(host, port, _Factory(self), timeout=10)

    def fail(self, code: int, msg: str) -> None:
        if self.closed or self._switch_after_all(msg) or self._without_softcam(msg):
            return
        watchlog.step("answered %d: %s" % (code, msg))
        try:
            if not self.request.startedWriting:
                self.request.setResponseCode(code)
                self.request.setHeader(b"Content-Type", b"text/plain; charset=utf-8")
                self.request.write(i18n.answer(self.request, msg).encode("utf-8"))
        except Exception:
            pass
        self._finish()

    def refused(self, status: bytes) -> None:
        """By the stream server. openATV answers "409 Conflict" to a transcoded stream when its encoders are taken, and also when
        the receiver has none (seen on a Zgemma H17 on 2026-12-26). The page only sees the code: one for each."""
        if b" 409" not in status or not self.params:
            self.fail(502, "The receiver's stream server refused the channel (%s)" % status.decode("latin-1"))
        elif watchlog.encoders():
            self.fail(503, "The receiver's encoder is busy. Try again in a moment.")
        else:
            self.fail(501, "This receiver doesn't seem able to convert video: choose the quality Original.")

    def upstream_lost(self) -> None:
        if self.flowing and not self.closed:
            watchlog.step("the receiver ended the stream after %d kB" % (self.sent // 1000))
        if not self.flowing:
            self.fail(502, "The receiver's stream ended before any picture")  # or tries again
        else:
            self._finish()

    def _client_gone(self, _: Any) -> None:
        if not self.closed:
            watchlog.step("the browser left after %d kB" % (self.sent // 1000))
        self.closed = True
        if self.watchdog:
            self.watchdog.cancel()
        if self.upstream is not None:
            self.upstream.loseConnection()
        self._uncount()

    def _finish(self) -> None:
        if self.watchdog:
            self.watchdog.cancel()
        if self.upstream is not None:
            self.upstream.loseConnection()
        if not self.closed:
            self.closed = True
            try:
                self.request.unregisterProducer()
            except Exception:
                pass
            try:
                self.request.finish()
            except Exception:
                pass
        self._uncount()

    def _uncount(self) -> None:
        _open.discard(self)
        if self.counted:
            self.counted = False
            ctl = controller()
            ctl.active_streams = max(0, ctl.active_streams - 1)
