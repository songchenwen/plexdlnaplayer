import asyncio
from datetime import timedelta, datetime
import random
from time import monotonic
from threading import Thread, current_thread

import aiohttp
from dotmap import DotMap
from starlette.datastructures import QueryParams

from plex.play_queue import PlayQueue
from utils import parse_timedelta, convert_volume, g, pms_header, fallback_charset, clamp_elapsed
from settings import settings

adapters = {}

# How long one auto advance stays claimed before another may be scheduled for
# the same track. Only a backstop: the claim is normally released the moment
# the next track is selected.
ADVANCE_CLAIM_SECONDS = 5

# How close to the end a track must have got for a stop to count as it ending.
# Measured against where playback should be by now, not the last position read:
# a slow renderer can leave long gaps between readings, so the last one may be
# well short of the end.
END_TOLERANCE_MS = 5000

# How long after a track is started a STOPPED from the renderer is still
# reported to Plex as playing. Slow renderers report STOPPED while they load a
# track, and a controller that sees "stopped" may send stop and end the queue.
# Only a cap: the new track reaching PLAYING ends it sooner.
ADVANCE_GRACE_SECONDS = 30


def adapter_by_device(device, query_params: QueryParams = None):
    a = adapters.get(device.uuid, None)
    if a is None:
        a = PlexDlnaAdapter(device, query_params)
        adapters[device.uuid] = a
    elif query_params is not None:
        a.plex_lib.update(query_params)
    return a


def remove_adapter(adapter):
    adapter.stop_plex_tv_notify()
    del adapters[adapter.dlna.uuid]


class PlexLib(object):

    def __init__(self):
        self.protocol = ''
        self.address = ''
        self.port = ''
        self.token = ''
        self.machine_id = ''

    def build_url(self, resource, token=True):
        protocol, address = self.protocol, self.address
        if settings.force_http and address and address.endswith(".plex.direct"):
            # plex.direct encodes the server address in its first label, as
            # 10-0-0-14.<hash>.plex.direct for IPv4 and the dashed form of the
            # address for IPv6.
            head = address.split(".")[0]
            if settings.plex_lan_address:
                address = settings.plex_lan_address
                protocol = "http"
            elif head.count("-") == 3 and head.replace("-", "").isdigit():
                address = head.replace("-", ".")
                protocol = "http"
            else:
                # An IPv6 plex.direct name cannot be rewritten to something a
                # renderer can fetch without being told the address to use.
                print(f"FORCE_HTTP is set but no LAN address can be derived from "
                      f"{address}; set PLEX_LAN_ADDRESS to the server's LAN address")
        url = f"{protocol}://{address}:{self.port}{resource}"
        if token:
            if "?" in resource:
                url += f"&X-Plex-Token={self.token}"
            else:
                url += f"?X-Plex-Token={self.token}"
        return url

    def update(self, query: QueryParams):
        if query is None:
            return
        self.protocol = query.get("protocol", self.protocol)
        self.address = query.get("address", self.address)
        self.port = int(query.get("port", self.port))
        self.token = query.get("token", self.token)
        self.machine_id = query.get("machineIdentifier", self.machine_id)

    def get_info(self):
        return dict(protocol=self.protocol,
                    address=self.address,
                    port=self.port,
                    machineIdentifier=self.machine_id)

    def get_queue(self, container_key):
        return PlayQueue(container_key, self)

    def get_timeline(self):
        return self.build_url("/:/timeline", token=False)


class DlnaState(object):
    changing_attrs = ("state", "volume", "elapsed", "current_uri", "current_track_duration", "muted")

    def __init__(self, adapter, state_change_callback=None):
        self.adapter = adapter
        self.dlna = adapter.dlna
        self._state = None
        self._volume = None
        self._elapsed = 0
        self._current_uri = None
        self._current_track_duration = None
        self._muted = None

        self.looping_thread: Thread = None
        self._thread_should_stop = False
        self.running_loop: asyncio.AbstractEventLoop = None
        self.state_change_callback = state_change_callback
        self._changed_state = None
        self.change_session_lock = None
        self._check_all_next_loop = False
        self.looping_wait_event: asyncio.Event = None
        self.last_access_time = datetime.utcnow()
        self.start_looping()

    def start_looping(self):
        print(f"{self.dlna} state start looping")
        self.looping_thread = Thread(target=self.background_loop,
                                     name=f"Dlna State Thread {str(self.dlna)}")
        self.looping_thread.start()

    def background_loop(self):
        self.running_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.running_loop)
        self.running_loop.run_until_complete(self._check_loop())

    def begin_change_session(self):
        self._changed_state = DotMap()

    def end_change_session(self):
        s = self._changed_state
        self._changed_state = None
        return s

    @property
    def check_all_next_loop(self):
        return self._check_all_next_loop

    @check_all_next_loop.setter
    def check_all_next_loop(self, value: bool):
        def set_value():
            if self._check_all_next_loop != value:
                self._check_all_next_loop = value
                if value:
                    self.looping_wait_event.set()
        if current_thread() == self.looping_thread:
            set_value()
        elif self.running_loop is not None:
            self.running_loop.call_soon_threadsafe(set_value)
        else:
            # The state loop has already stopped, which is exactly what happens
            # during shutdown: there is no loop left to schedule onto, and the
            # flag only matters to a loop that will not run again. Setting it
            # directly keeps shutdown from dying on the way out.
            set_value()

    def __setattr__(self, key, value):
        if key in DlnaState.changing_attrs:
            old_value = self.__getattr__("_" + key)
            if old_value != value and self._changed_state is not None:
                self._changed_state[key] = value
                self._changed_state.old[key] = old_value
            object.__setattr__(self, "_" + key, value)
        else:
            object.__setattr__(self, key, value)

    def __getattr__(self, item):
        if item in DlnaState.changing_attrs:
            self.last_access_time = datetime.utcnow()
            if asyncio.get_running_loop() != self.running_loop:
                self.running_loop.call_soon_threadsafe(self.looping_wait_event.set)
            return object.__getattribute__(self, "_" + item)
        return object.__getattribute__(self, item)

    def __del__(self):
        self._thread_should_stop = True
        self.looping_thread.join()
        self.looping_thread = None

    def __repr__(self):
        return f"{self.dlna.name}: state {self.state} {self.elapsed} {self.volume} " \
               f"{self.muted} {self.current_track_duration} {self.current_uri}"

    async def check(self, client: aiohttp.ClientSession, check_count=0):
        position_check_count = 1
        volume_check_count = 12
        state_check_count = 10
        muted_check_count = 51
        checks = []
        results = []
        position_info = DotMap()
        state = DotMap()
        volume = DotMap()
        muted = DotMap()
        if check_count % position_check_count == 0 or self.check_all_next_loop:
            checks.append(self.dlna.GetPositionInfo(client=client))
            results.append(position_info)
        if check_count % state_check_count == 0 or self.state == "TRANSITIONING" or self.check_all_next_loop:
            checks.append(self.dlna.GetTransportInfo(client=client))
            results.append(state)
        if check_count % volume_check_count == 0 or self.check_all_next_loop:
            checks.append(self.dlna.GetVolume(client=client))
            results.append(volume)
        if check_count % muted_check_count == 0:
            checks.append(self.dlna.GetMute(client=client))
            results.append(muted)
        if self.check_all_next_loop:
            self.check_all_next_loop = False
        try:
            for idx, r in enumerate(await asyncio.gather(*checks)):
                results[idx].result = r
        except Exception as e:
            # Deliberately not behind __debug__: the image runs python -OO, and a
            # silent failure here means position/volume/state stop updating with no
            # indication anywhere of why.
            print(f"dlna {self.dlna.name} state loop error {str(e)}")
        self.begin_change_session()
        if position_info and position_info.result:
            position_info = position_info.result
            # Either may be absent: NOT_IMPLEMENTED is the ordinary answer from
            # a renderer that does not track position. Keep the last known value
            # rather than reporting a position of zero that never moves.
            elapsed = parse_timedelta(position_info.RelTime)
            if elapsed is not None:
                self.elapsed = int(elapsed.total_seconds() * 1000)
            self.current_uri = position_info.TrackURI
            duration = parse_timedelta(position_info.TrackDuration)
            if duration is not None:
                self.current_track_duration = int(duration.total_seconds() * 1000)
            if not state and not self._changed_state and self.state in ("TRANSITIONING", "PLAYING"):
                if __debug__:
                    print(f"dlna {self.dlna.name} no eplased change? retry state")
                try:
                    state.result = await self.dlna.GetTransportInfo(client=client)
                except Exception:
                    pass
        if state and state.result:
            state = state.result
            self.state = state.CurrentTransportState
        if volume and volume.result:
            volume = volume.result
            volume = int(volume.CurrentVolume)
            self.volume = convert_volume(volume, self.dlna.volume_max, self.dlna.volume_min, 100, 0, 1)
        if muted and muted.result:
            muted = muted.result
            self.muted = muted.CurrentMute
        changed_state = self.end_change_session()
        if changed_state and self.state_change_callback:
            # if __debug__:
            #     print(f"{self.dlna.name} check loop {changed_state.toDict()} {self} in thread {current_thread().name}")
            self.state_change_callback(changed_state)

    @property
    def loop_interval(self):
        if datetime.utcnow() - self.last_access_time >= timedelta(seconds=90) \
                and self.state not in ("PLAYING", "TRANSITIONING"):
            return 60
        return 0.8

    async def wait_for_next_loop(self):
        try:
            await asyncio.wait_for(self.looping_wait_event.wait(), timeout=self.loop_interval)
        except Exception:
            pass
        self.looping_wait_event.clear()

    async def _check_loop(self):
        print(f"state loop {self.dlna.name} begin in {current_thread().name}")
        if self.change_session_lock is None:
            self.change_session_lock = asyncio.Lock()
        if self.looping_wait_event is None:
            self.looping_wait_event = asyncio.Event()
        async with aiohttp.ClientSession(loop=self.running_loop,
                                         fallback_charset_resolver=fallback_charset) as client:
            check_count = 0
            one_batch_count = 500
            while not self._thread_should_stop:
                async with self.change_session_lock:
                    try:
                        await self.check(client, check_count=check_count)
                    except Exception as e:
                        # One unusable answer from a renderer used to end this
                        # loop, and update() then discards every change with
                        # "no running loop": that device reports nothing again
                        # until the bridge restarts.
                        print(f"dlna {self.dlna.name} state loop error, continuing: "
                              f"{e.__class__.__name__} {e}")
                check_count += 1
                if check_count > one_batch_count:
                    check_count = 0
                await self.wait_for_next_loop()
        print(f"{self.dlna.name} state loop {self.dlna.name} stopped")
        self.running_loop = None

    def update(self, state: str = "", uri: str = "", position: str = ""):
        elapsed = ""
        if position:
            parsed = parse_timedelta(position)
            elapsed = "" if parsed is None else int(parsed.total_seconds() * 1000)
        if (state == "" or self.state == state) and (uri == "" or self.current_uri == uri) and (elapsed == "" or self.elapsed == elapsed):
            return
        if self.running_loop is None:
            print(f"{self.dlna.name} state update discard due to no running loop {state} {uri} {position}")
            return
        if current_thread() == self.looping_thread:
            self.running_loop.create_task(self.update_in_thread(state=state, uri=uri, elapsed=elapsed))
        else:
            asyncio.run_coroutine_threadsafe(self.update_in_thread(state=state, uri=uri, elapsed=elapsed),
                                             self.running_loop)

    async def update_in_thread(self, state="", uri="", elapsed=""):
        if state == "":
            state = self.state
        if uri == "":
            uri = self.current_uri
        if elapsed == "":
            elapsed = self.elapsed
        if self.state == state and self.current_uri == uri and self.elapsed == elapsed:
            return
        if __debug__:
            print(f"{self.dlna.name} real update state from sub {state} {uri} {elapsed}")
        async with self.change_session_lock:
            if __debug__:
                print(f"{self.dlna.name} real update state from sub in lock {state} {uri} {elapsed}")
            self.begin_change_session()
            self.state = state
            self.current_uri = uri
            self.elapsed = elapsed
            changed = self.end_change_session()
            if changed and self.state_change_callback:
                self.state_change_callback(changed)


class PlexDlnaAdapter(object):

    def __init__(self, dlna, query: QueryParams = None):
        print(f"init adapter for {dlna} in thread {current_thread().name}")
        self.dlna = dlna
        self.plex_lib = PlexLib()
        if query is not None:
            self.plex_lib.update(query)
        self.queue = None
        self.state: DlnaState = DlnaState(self, self.state_changed_callback)
        self._plex_tv_task = None
        self.shuffle = 0
        self.plex_bind_token = settings.get_token_for_uuid(self.dlna.uuid)
        self.no_notice = False
        self.loop = asyncio.get_running_loop()
        self.wait_state_change_events = []
        self.delay_stop_state_looping_task: asyncio.Task = None
        self.waiting_sub = 0
        self.current_track_info = None
        # The track an auto advance has already been scheduled away from, so a
        # second trigger for the same boundary cannot schedule another.
        self._advanced_from_key = None
        self._advance_claim_until = 0
        # When elapsed or state last changed, for _reached_end.
        self._elapsed_seen_at = None
        # Until when a STOPPED is reported to Plex as playing; see ADVANCE_GRACE_SECONDS.
        self._advancing_until = 0
        # The URI being started and the position it starts from; that track
        # playing on from there ends the grace early.
        self._starting_uri = None
        self._starting_offset = 0

    def check_auto_next(self, changed: DotMap):
        if self.queue is None:
            return False
        if changed.state and changed.state != "PLAYING" and changed.old.state == "TRANSITIONING":
            return False
        if self._advance_already_scheduled():
            return False

        def claim_advance():
            """Mark this boundary as handled, before anything is awaited.

            Both branches below can fire for the same track ending, from
            separate state notifications a millisecond apart, and auto_next is
            handed to another loop rather than run here. Claiming after the
            await would therefore claim nothing. Seen live as one boundary
            advancing three times and taking two tracks with it.
            """
            self._advanced_from_key = getattr(self.current_track_info, "key", None)
            self._advance_claim_until = monotonic() + ADVANCE_CLAIM_SECONDS
            self._advancing_until = monotonic() + ADVANCE_GRACE_SECONDS
            self._starting_uri = None

        async def auto_next():
            if self.queue.repeat == 1:
                await self.play_selected_queue_item()
            elif self.queue.repeat == 2 and \
                    (await self.queue.selected_offset()) >= (await self.queue.total_count() - 1) and \
                    self.shuffle == 0:
                await self.queue.set_selected_offset(0)
                await self.play_selected_queue_item()
            else:
                await self.next()

        if self.state.current_uri is not None and not changed.state and not changed.uri and self.current_track_info:
            if (changed.elapsed == 0 < changed.old.elapsed <= self.current_track_info.duration
                and self._reached_end(changed.old.elapsed, self.current_track_info.duration)) \
                    or (
                    changed.elapsed and changed.elapsed > changed.old.elapsed and
                    self.current_track_info.duration // 1000 * 1000 <= changed.elapsed <= self.current_track_info.duration):
                self.no_notice = True
                print(f"auto next stopped {self.state.state}, elapsed: {changed.old.elapsed} -> {changed.elapsed}, "
                      f"{self.current_track_info.duration}")
                claim_advance()
                self.state.update(state="TRANSITIONING", uri=None)
                asyncio.run_coroutine_threadsafe(auto_next(), self.loop)
                self.no_notice = False
                return True
        elif not changed.uri and changed.old.state == "PLAYING" and changed.state == "STOPPED" \
                and self.state.current_track_duration > 0 \
                and self._reached_end(self._furthest_position(changed), self.state.current_track_duration):
            self.no_notice = True
            print(f"auto next transitioning {changed.old.state} {changed.state}")
            claim_advance()
            self.state.update(state="TRANSITIONING", uri=None)
            asyncio.run_coroutine_threadsafe(auto_next(), self.loop)
            self.no_notice = False
            return True
        return False

    def _furthest_position(self, changed):
        """The furthest position known around a change.

        A renderer can reset the position to 0 in the same update as STOPPED,
        or report the real position only after a 0, so neither the old nor the
        new value alone is the last real position.
        """
        old = changed.old.elapsed if "elapsed" in changed.old else None
        return max(old or 0, self.state.elapsed or 0)

    def _reached_end(self, last_elapsed, duration):
        """Whether playback, last seen at last_elapsed, should have got to the end.

        Adds the time played since that reading, which is all PLAYING: any
        state change resets the clock.
        """
        if not duration or last_elapsed is None:
            return False
        seen_at = getattr(self, "_elapsed_seen_at", None)
        played_since = (monotonic() - seen_at) * 1000 if seen_at is not None else 0
        return duration - (last_elapsed + played_since) <= END_TOLERANCE_MS

    def _new_track_has_started(self):
        """Whether the track being started is really playing, ending the grace.

        A renderer switching tracks can report PLAYING for the outgoing track,
        PLAYING for the new URI before it has loaded it, and the old track's
        position against the new URI, all before going STOPPED to load. Only
        the new URI playing from just past where it was started counts.
        """
        if getattr(self, "_starting_uri", None) is None:
            return False
        if self.state.state != "PLAYING" or self.state.current_uri != self._starting_uri:
            return False
        start = getattr(self, "_starting_offset", 0)
        return start < (self.state.elapsed or 0) <= start + ADVANCE_GRACE_SECONDS * 1000

    def _advance_already_scheduled(self):
        """Whether this track has already been advanced away from.

        Released as soon as another track is selected, so a genuinely short
        track is never held back; the deadline only covers an advance that
        never arrived.
        """
        if self._advanced_from_key is None:
            return False
        if monotonic() >= self._advance_claim_until:
            self._advanced_from_key = None
            return False
        if getattr(self.current_track_info, "key", None) != self._advanced_from_key:
            self._advanced_from_key = None
            return False
        return True

    def state_changed_callback(self, changed_state: DotMap):
        if self.loop.is_closed():
            return
        if __debug__ or 'elapsed' not in changed_state.keys() or len(changed_state.keys()) > 2 or \
                not (0 <= changed_state.elapsed - changed_state.old.elapsed <= 1000):
            print(f"{self.dlna.name} state change notified {changed_state.toDict()}")
        n = self.check_auto_next(changed_state)
        if 'elapsed' in changed_state or 'state' in changed_state:
            self._elapsed_seen_at = monotonic()
        if self._new_track_has_started():
            self._advancing_until = 0
            self._starting_uri = None
        if not n:
            asyncio.run_coroutine_threadsafe(self.state_changed(changed_state), self.loop)

    async def state_changed(self, changed_state: DotMap):
        def wanted(e):
            if not e['interesting_fields']:
                return True
            # `continue` here used to continue this loop rather than move to the
            # next waiter, so an event interested in two fields that both
            # changed was queued for removal twice, and the second remove()
            # raised ValueError out of a task nothing awaits.
            for f in e['interesting_fields']:
                if f in changed_state.keys():
                    return True
            if "elapsed_jump" in e['interesting_fields']:
                if "elapsed" in changed_state and not (0 <= changed_state.elapsed - changed_state.old.elapsed <= 1000):
                    return True
            return False

        woken = [e for e in self.wait_state_change_events if wanted(e)]
        for e in woken:
            e['event'].set()
        self.wait_state_change_events = [e for e in self.wait_state_change_events if e not in woken]

    async def wait_for_event(self, timeout=None, interesting_fields=None):
        event = asyncio.Event()
        self.wait_state_change_events.append(dict(event=event, interesting_fields=interesting_fields))
        if len(self.wait_state_change_events) > 3:
            e = self.wait_state_change_events.pop()
            e['event'].set()
        try:
            await asyncio.wait_for(event.wait(), timeout)
        except asyncio.exceptions.TimeoutError:
            pass

    async def play_media(self, container_key, key=None, offset=0, paused=False, query_params: QueryParams = None):
        if query_params is not None:
            self.plex_lib.update(query_params)
        self.state.update(uri=None)
        self.queue = self.plex_lib.get_queue(container_key)
        await self.queue.get_info()
        await self.play_selected_queue_item(offset=offset, paused=paused)

    async def play_selected_queue_item(self, offset=0, paused=False):
        self._advancing_until = 0 if paused else monotonic() + ADVANCE_GRACE_SECONDS
        self.state.update(state="TRANSITIONING")
        self.state.check_all_next_loop = True
        track = await self.queue.selected_track()
        url = self.queue.url_for_track(track)
        self._starting_uri = url
        self._starting_offset = offset
        print(f"{self.dlna.name} play {url}")
        if url == self.state.current_uri:
            self.state.update(uri=None)
        # Before the round trip, not after: until this is updated the auto
        # advance claim still points at the track that just ended.
        self.current_track_info = track
        await self.dlna.SetAVTransportURI(url)
        if paused:
            await self._pause_when_ready()
        else:
            await self._start_when_ready()
        if offset != 0:
            # After the transport is going, not before. A stopped renderer
            # offers Play and nothing else, so a Seek issued here used to be
            # refused outright and resuming a track mid-way never worked.
            await self._seek_when_allowed(offset)

    async def _start_when_ready(self, timeout=2.0):
        """Issue Play once the renderer will take it, and not at all if it will not.

        This was a flat one second sleep followed by an unconditional Play. The
        sleep is too long for a renderer that is ready at once and too short for
        one that is not, and 701 Transition not available is not retried, so a
        Play sent at the wrong moment is simply lost.

        A renderer that already started on its own reports Pause and Stop but
        not Play, which is indistinguishable from "still settling" unless both
        are read from the same answer. Waiting for Play alone therefore waits
        out the whole timeout on every renderer that auto-starts, which is
        slower than the sleep it replaces rather than faster.

        Bounded as a whole rather than per attempt, since one control request to
        a renderer that is not answering can spend the entire retry budget.
        """
        try:
            actions = await asyncio.wait_for(self._settled_actions(), timeout)
        except asyncio.TimeoutError:
            actions = None
        if actions is None:
            # The renderer cannot say, or never settled. Fall back to the last
            # state the bridge saw, which is what it did before.
            if self.state.state != "PLAYING":
                await self.play()
        elif "Play" in actions:
            await self.play()

    async def _pause_when_ready(self, timeout=2.0):
        """Pause only a transport that is playing.

        One that is not is already what paused=1 asks for, and answers 701.
        pause() reports PAUSED_PLAYBACK before issuing the command, so a
        refused Pause left the bridge claiming a state the renderer was not in.
        """
        try:
            actions = await asyncio.wait_for(self._settled_actions(), timeout)
        except asyncio.TimeoutError:
            actions = None
        if actions is None or "Pause" in actions:
            await self.pause()
        else:
            print(f"{self.dlna.name} nothing to pause, transport is not playing")

    async def _seek_when_allowed(self, offset, timeout=2.0):
        """Seek once the renderer will accept it.

        Renderers that do not report their actions are asked straight away,
        which is what happened unconditionally before. One that reports them
        and never offers Seek is not asked: that can only return 710.
        """
        try:
            await asyncio.wait_for(self._wait_for_action("Seek"), timeout)
        except asyncio.TimeoutError:
            print(f"{self.dlna.name} not seeking: transport never offered Seek")
            return
        await self.seek(offset)

    async def _wait_for_action(self, action):
        while True:
            actions = await self.allowed_actions()
            if actions is None or action in actions:
                return
            await asyncio.sleep(0.2)

    async def _settled_actions(self):
        """The transport actions once the renderer is startable or already started.

        None when the renderer does not report its actions at all, having first
        waited the second that the caller used to wait unconditionally.
        """
        while True:
            actions = await self.allowed_actions()
            if actions is None:
                await asyncio.sleep(1)
                return None
            if actions & {"Play", "Pause"}:
                return actions
            await asyncio.sleep(0.2)

    async def refresh_queue(self, playQueueID):
        await self.queue.refresh_queue(playQueueID)
        while len(self.wait_state_change_events) > 0:
            e = self.wait_state_change_events.pop()
            e['event'].set()

    async def play(self):
        await self.dlna.Play()
        self.state.check_all_next_loop = True

    async def stop(self):
        self._advancing_until = 0
        self._starting_uri = None
        self.state.update(state="STOPPED", uri=None)
        self.current_track_info = None
        await self.dlna.Stop()
        self.state.check_all_next_loop = True

    async def pause(self):
        self.state.update(state="PAUSED_PLAYBACK")
        await self.dlna.Pause()
        self.state.check_all_next_loop = True

    async def prev(self):
        if self.state.elapsed <= 5 * 1000:
            await self.next(revert=True)
        else:
            await self.seek(0)

    async def next(self, revert=False):
        direction = -1 if revert else 1
        current_offset = await self.queue.selected_offset()
        if self.shuffle > 0 and await self.queue.allow_shuffle():
            current_offset = random.choice(range(await self.queue.total_count()))
        else:
            current_offset += direction
        if current_offset >= await self.queue.total_count() or current_offset < 0:
            await self.stop()
            return
        self.state.update(state="TRANSITIONING")
        print(f"will play position {current_offset}")
        await self.queue.set_selected_offset(current_offset)
        await self.play_selected_queue_item()

    async def skip_to_track(self, key):
        self.state.update(state="TRANSITIONING")
        await self.queue.select_track_key(key)
        await self.play_selected_queue_item()

    async def seek(self, offset):
        await self.dlna.Seek(str(timedelta(milliseconds=offset)))

    async def get_elapsed(self):
        position_info = await self.dlna.GetPositionInfo()
        if position_info is None:
            return 0
        t = position_info.RelTime
        t = parse_timedelta(t)
        return int(t.total_seconds() * 1000)

    async def get_volume(self):
        volume = await self.dlna.GetVolume()
        volume = int(volume.CurrentVolume)
        return convert_volume(volume, self.dlna.volume_max, self.dlna.volume_min, 100, 0, 1)

    async def set_volume(self, volume):
        volume = convert_volume(volume, 100, 0, self.dlna.volume_max, self.dlna.volume_min, self.dlna.volume_step)
        await self.dlna.SetVolume(volume)
        self.state.check_all_next_loop = True

    async def is_muted(self):
        mute = await self.dlna.GetMute()
        return mute.CurrentMute

    async def allowed_actions(self):
        """Which transport commands the renderer will accept right now.

        Optional, so renderers that do not implement it return None and callers
        carry on as before rather than reading silence as a refusal.
        """
        if not await self.dlna.supports("GetCurrentTransportActions"):
            return None
        try:
            r = await self.dlna.GetCurrentTransportActions()
        except Exception as e:
            print(f"{self.dlna.name} could not read transport actions: {e}")
            return None
        # control() reports a failed request as None rather than raising
        if r is None:
            return None
        return {a.strip() for a in str(r.Actions or "").split(",") if a.strip()}

    def start_plex_tv_notify(self):
        # The handle has to be kept. Nothing cancelled this task, so every
        # registration left another forever-loop calling plex.tv every 60s
        # against a dead adapter. That was survivable only while a removed
        # renderer never came back; now that discovery can re-register one, a
        # flapping device would leak a task per cycle.
        if self._plex_tv_task is not None and not self._plex_tv_task.done():
            return
        self._plex_tv_task = asyncio.create_task(self._update_plex_tv_connection_loop())

    def stop_plex_tv_notify(self):
        if self._plex_tv_task is not None:
            self._plex_tv_task.cancel()
            self._plex_tv_task = None

    async def _update_plex_tv_connection_loop(self):
        while True:
            try:
                await self.update_plex_tv_connection()
            except Exception:
                pass
            await asyncio.sleep(60)

    async def update_plex_tv_connection(self):
        if not settings.host_ip:
            return
        if not self.plex_bind_token:
            self.plex_bind_token = settings.get_token_for_uuid(self.dlna.uuid)
            if not self.plex_bind_token:
                return
        await g.http.put(f"https://plex.tv/devices/{self.dlna.uuid}?X-Plex-Token={self.plex_bind_token}",
                         data={"Connection[][uri]": f"http://{settings.host_ip}:{settings.http_port}"},
                         headers=pms_header(self.dlna))

    def update_state(self, info):
        if info.propertyset:
            info = info.propertyset.property.LastChange.Event.InstanceID
        else:
            return
        state = info.TransportState['@val']
        uri = info.AVTransportURI['@val']
        pos = info.RelativeTimePosition['@val']
        if not state and not uri and not pos:
            print("ignoring notice no info")
            return
        if not state:
            state = ""
        if not uri:
            uri = ""
        if not pos:
            pos = ""
        if __debug__:
            print(f"{self.dlna.name} update state from sub {state} {uri} {pos}")
        self.state.update(state=state, uri=uri, position=pos)

    @property
    def plex_state(self):
        if self.state.state is None:
            return None
        if self.state.state == "PLAYING":
            return "playing"
        if self.state.state in ("STOPPED", "NO_MEDIA_PRESENT") and \
                monotonic() < getattr(self, "_advancing_until", 0):
            return "playing"
        if self.state.state == "STOPPED":
            return "stopped"
        if self.state.state == "NO_MEDIA_PRESENT":
            return "stopped"
        if self.state.state == "PAUSED_PLAYBACK":
            return "paused"
        if self.state.state == "TRANSITIONING":
            return "playing"

    async def get_pms_state(self):
        if self.state is None:
            return None
        d = await self.get_state()
        keys = ['state', 'ratingKey', 'key', 'time', 'duration', 'playQueueItemID', 'shuffle', 'repeat', 'containerKey']
        not_wanted_keys = []
        for k, _ in d.items():
            if k not in keys:
                not_wanted_keys.append(k)
        for k in not_wanted_keys:
            del d[k]
        d['X-Plex-Token'] = self.plex_lib.token
        return d

    async def get_state(self):
        # No `self.state == "STOPPED"` clause here. One was written, but
        # self.state is a DlnaState and defines no __eq__, so it never once
        # matched and a stopped player has always answered with full metadata.
        # Making it work now would change what every controller receives on
        # stop, which is not a change to make blind, so the long-standing
        # behaviour stays and the dead clause goes.
        if self.state is None or self.queue is None:
            return {}
        lib_info = self.plex_lib.get_info()
        shuffle = self.shuffle
        if shuffle > 0 and not await self.queue.allow_shuffle():
            shuffle = 0
        track_info = await self.queue.get_track_info()
        time = clamp_elapsed(self.state.elapsed, track_info.get('duration'))
        volume = self.state.volume
        mute = self.state.muted
        state = {
            'state': self.plex_state,
            'time': time,
            'volume': volume,
            'mute': mute,
            'shuffle': shuffle,
            'repeat': self.queue.repeat
        }
        state.update(track_info)
        state.update(lib_info)
        return state

    def __del__(self):
        self.state._thread_should_stop = True
        del self.state
