import os
import queue
import threading
import time

from kivy.clock import Clock
from kivy.graphics import Color, Rectangle
from kivy.graphics.fbo import Fbo
from kivy.graphics import opengl as gl
from kivy.logger import Logger
from kivy.metrics import Metrics
from kivy.properties import (BooleanProperty, NumericProperty, OptionProperty,
                             StringProperty)
from kivy.uix.widget import Widget

from utilities import eventlog
from utilities import libmpv_loader

libmpv_loader.load_libmpv()

import mpv  # pylint: disable=wrong-import-position,import-error

# Hardware decoding (copy-back) re-initialises the decoder on every seek and
# can intermittently wedge on some footage/drivers, which freezes the video
# output. These clips are 1080p30, so software decoding is cheap and robust.
# Override with FMB_HWDEC=auto-safe (or auto-copy) if you need 4K performance.
_HWDEC = os.environ.get('FMB_HWDEC', 'no')

_pending_terminations = []
_termination_lock = threading.Lock()


def _terminate_async(player):
    """Terminate a libmpv instance off the UI thread (can block ~250ms)."""

    def run():
        try:
            player.terminate()
            eventlog.event('mpv_terminate_done')
        except Exception:  # pylint: disable=broad-exception-caught
            Logger.exception('MpvVideo: error terminating player')
        finally:
            with _termination_lock:
                if thread in _pending_terminations:
                    _pending_terminations.remove(thread)

    thread = threading.Thread(target=run, name='MpvTerminate', daemon=True)
    with _termination_lock:
        _pending_terminations.append(thread)
    thread.start()


def wait_for_terminations(timeout=10.0):
    """Wait for background mpv terminations (used when the app is closing)."""
    deadline = time.time() + timeout
    for thread in list(_pending_terminations):
        thread.join(max(0.0, deadline - time.time()))


class MpvVideo(Widget):
    """A Kivy widget that plays video through libmpv's OpenGL render API.

    It mirrors the small part of the Kivy ``Video`` widget interface that the
    rest of the application relies on (``source``, ``state``, ``position``,
    ``duration``, ``loaded`` and ``seek``).
    """

    source = StringProperty(None, allownone=True)
    state = OptionProperty('stop', options=['play', 'pause', 'stop'])
    position = NumericProperty(0)
    duration = NumericProperty(0)
    loaded = BooleanProperty(False)
    volume = NumericProperty(1.0)
    speed = NumericProperty(1.0)

    def __init__(self, **kwargs):
        super().__init__(**kwargs)

        self._initialised = False
        self._closed = False
        self._render_ctx = None
        self._fbo = None
        self._proc_address_fn = None
        self._redraw_scheduled = False
        self._suppress_state_command = False
        self._position_pending = False
        self._pending_position = 0.0
        self._ended = False
        self._frames_rendered = 0
        self._last_frames = 0
        self._last_frames_time = time.monotonic()
        self._command_queue = queue.Queue()
        self._command_thread = None
        self._command_stop = False

        with self.canvas:
            Color(1, 1, 1, 1)
            self._rectangle = Rectangle(pos=self.pos, size=self.size)

        self.bind(pos=self._update_rectangle)
        self.bind(size=self._update_rectangle)

        self._create_player()

        self.bind(source=self._on_source)
        self.bind(state=self._on_state)
        self.bind(volume=self._on_volume)
        self.bind(speed=self._on_speed)

        self._initialised = True

    # ------------------------------------------------------------------ setup

    def _create_player(self):
        self._mpv = mpv.MPV(
            vo='libmpv',
            terminal=False,
            osc=False,
            input_default_bindings=False,
            input_vo_keyboard=False,
            keep_open='yes',
            hwdec=_HWDEC,
        )

        self._mpv.observe_property('time-pos', self._on_mpv_time_pos)
        self._mpv.observe_property('duration', self._on_mpv_duration)
        self._mpv.observe_property('pause', self._on_mpv_pause)
        self._mpv.observe_property('eof-reached', self._on_mpv_eof)

        self._mpv.event_callback('file-loaded')(self._on_file_loaded)

        def get_proc_address(_ctx, name):
            return libmpv_loader.gl_get_proc_address(name)

        self._proc_address_fn = mpv.MpvGlGetProcAddressFn(get_proc_address)

        self._render_ctx = mpv.MpvRenderContext(
            self._mpv,
            'opengl',
            opengl_init_params={'get_proc_address': self._proc_address_fn},
        )
        self._render_ctx.update_cb = self._on_mpv_update

        # All normal libmpv commands/property changes are issued from this
        # worker thread. libmpv must not have normal API called from the render
        # (main/GL) thread or the core can wedge; the main thread only calls the
        # mpv_render_* functions.
        self._command_thread = threading.Thread(target=self._command_loop,
                                                name='MpvCommand', daemon=True)
        self._command_thread.start()

        # Watchdog: if frames stop arriving while playing (e.g. an update
        # callback was missed, or the video output stalled), log it and try to
        # kick the render loop so a transient stall can recover.
        Clock.schedule_interval(self._render_watchdog, 1.0)

    # --------------------------------------------------------------- playback

    def load(self, path):
        if self._mpv is None:
            return

        Logger.info(f'MpvVideo: load {path}')
        eventlog.event('mpv_load', path=path)

        self.loaded = False
        self._ended = False
        self.position = 0
        self.duration = 0

        try:
            # Asynchronous so the UI thread never blocks inside libmpv. A
            # synchronous seek/load can deadlock with the OpenGL render API
            # (the core waits for a frame the blocked UI thread must render).
            self._command_async('loadfile', path, 'replace')
        except Exception:  # pylint: disable=broad-exception-caught
            Logger.exception('MpvVideo: error loading file')

    def unload(self):
        eventlog.event('mpv_unload')
        self._command_async('stop')
        self.loaded = False

    def seek(self, fraction, precise=False):
        if self._mpv is None:
            return

        precision = 'exact' if precise else 'keyframes'
        self._command_async('seek', fraction * 100.0, 'absolute-percent', precision)

    def frame_step(self):
        self._command_async('frame-step')

    def frame_back_step(self):
        self._command_async('frame-back-step')

    def _command_async(self, name, *args):
        self._submit(lambda: self._do_command(name, args))

    def _do_command(self, name, args):
        player = self._mpv
        if player is None:
            return
        try:
            player.command_async(name, *args, callback=self._on_command_done)
        except Exception:  # pylint: disable=broad-exception-caught
            Logger.exception(f'MpvVideo: failed to queue command {name}')

    def _set_property(self, name, value):
        def apply():
            player = self._mpv
            if player is None:
                return
            try:
                setattr(player, name, value)
            except Exception:  # pylint: disable=broad-exception-caught
                Logger.exception(f'MpvVideo: failed to set {name}')

        self._submit(apply)

    def _submit(self, func):
        if self._command_stop:
            return
        self._command_queue.put(func)

    def _command_loop(self):
        while True:
            func = self._command_queue.get()
            if func is None:
                return
            try:
                func()
            except Exception:  # pylint: disable=broad-exception-caught
                Logger.exception('MpvVideo: command worker error')

    def _on_command_done(self, error, result):
        if error:
            Logger.warning(f'MpvVideo: command error: {error}')
            eventlog.event('mpv_command_error', error=str(error))
        return result

    # ------------------------------------------------------------ mpv events

    def _on_file_loaded(self, _event):
        hwdec = None
        try:
            hwdec = self._mpv.hwdec_current
        except Exception:  # pylint: disable=broad-exception-caught
            pass
        eventlog.event('mpv_file_loaded', hwdec=hwdec)
        Clock.schedule_once(self._apply_loaded, 0)

    def _apply_loaded(self, _dt):
        self.loaded = True

    def _on_mpv_time_pos(self, _name, value):
        if value is None:
            return
        self._pending_position = value
        if not self._position_pending:
            self._position_pending = True
            Clock.schedule_once(self._apply_position, 0)

    def _apply_position(self, _dt):
        self._position_pending = False
        self.position = self._pending_position

    def _on_mpv_duration(self, _name, value):
        if value is None:
            return
        Clock.schedule_once(lambda dt: self._apply_duration(value), 0)

    def _apply_duration(self, value):
        self.duration = value

    def _on_mpv_pause(self, _name, value):
        if value is None:
            return
        Clock.schedule_once(lambda dt: self._apply_pause(value), 0)

    def _apply_pause(self, value):
        if self._ended:
            return
        if value:
            self._set_state_from_mpv('pause')
        else:
            self._set_state_from_mpv('play')

    def _on_mpv_eof(self, _name, value):
        if value:
            Clock.schedule_once(lambda dt: self._on_reached_end(), 0)

    def _on_reached_end(self):
        eventlog.event('mpv_eof')
        self._ended = True
        self._set_state_from_mpv('stop')

    def _set_state_from_mpv(self, value):
        self._suppress_state_command = True
        try:
            self.state = value
        finally:
            self._suppress_state_command = False

    # ----------------------------------------------------------- properties

    def _on_source(self, _instance, value):
        if value:
            self.load(value)

    def _on_state(self, _instance, value):
        if not self._initialised or self._mpv is None or self._suppress_state_command:
            return

        eventlog.event('mpv_state', value=value)
        if value == 'play':
            if self._ended:
                self._ended = False
                self._command_async('seek', 0, 'absolute')
            self._set_property('pause', False)
        elif value == 'pause':
            self._set_property('pause', True)
        elif value == 'stop':
            self._command_async('stop')

    def _on_volume(self, _instance, value):
        if self._initialised and self._mpv is not None:
            self._set_property('volume', max(0.0, min(100.0, value * 100.0)))

    def _on_speed(self, _instance, value):
        if self._initialised and self._mpv is not None:
            self._set_property('speed', value)

    # -------------------------------------------------------------- rendering

    def _on_mpv_update(self):
        if self._closed or self._redraw_scheduled:
            return
        self._redraw_scheduled = True
        Clock.schedule_once(self._redraw, 0)

    def _redraw(self, _dt):
        self._redraw_scheduled = False

        if self._closed or self._render_ctx is None:
            return

        if self.width < 2 or self.height < 2:
            return

        try:
            if not self._ensure_fbo():
                return

            if not self._render_ctx.update():
                return

            self._render_frame()
        except Exception as error:  # pylint: disable=broad-exception-caught
            Logger.exception('MpvVideo: redraw failed')
            eventlog.event('mpv_redraw_error', error=repr(error))

    def _render_watchdog(self, _dt):
        if self._closed or self._render_ctx is None:
            return

        now = time.monotonic()
        if self.state != 'play':
            self._last_frames = self._frames_rendered
            self._last_frames_time = now
            return

        if self._frames_rendered != self._last_frames:
            self._last_frames = self._frames_rendered
            self._last_frames_time = now
            return

        if now - self._last_frames_time >= 2.0:
            eventlog.event('render_stalled', frames=self._frames_rendered,
                           pos=round(self.position, 2))
            self._last_frames_time = now
            # Reset the coalescing flag (in case an update callback was lost)
            # and pull a frame; this can recover a transient stall.
            self._redraw_scheduled = False
            self._redraw(0)

    def _ensure_fbo(self):
        width = int(round(self.width * Metrics.density))
        height = int(round(self.height * Metrics.density))

        if width < 2 or height < 2:
            return False

        if self._fbo is None:
            self._fbo = Fbo(size=(width, height), clear_color=(0, 0, 0, 1))
            self._rectangle.texture = self._fbo.texture
            eventlog.event('mpv_fbo_create', width=width, height=height)
        elif self._fbo.size != (width, height):
            self._fbo.size = (width, height)
            self._rectangle.texture = self._fbo.texture
            eventlog.event('mpv_fbo_resize', width=width, height=height)

        return True

    def _render_frame(self):
        fbo = self._fbo
        width, height = fbo.size

        # libmpv's hardware-decoded render path corrupts frames when GL
        # blending is enabled while it renders, so disable it for the render.
        gl.glDisable(gl.GL_BLEND)

        fbo.bind()
        try:
            fbo_id = gl.glGetIntegerv(gl.GL_FRAMEBUFFER_BINDING)[0]
            self._render_ctx.render(
                flip_y=True,
                opengl_fbo={'w': int(width), 'h': int(height), 'fbo': int(fbo_id)},
            )
        finally:
            fbo.release()

        # libmpv's render API disables blending and does not restore it. Kivy
        # otherwise re-applies its own program/textures/buffers while drawing,
        # so only the blend state has to be put back. This must not query the
        # GL state: those calls stall libmpv's hardware decoding pipeline.
        gl.glBlendFuncSeparate(gl.GL_SRC_ALPHA, gl.GL_ONE_MINUS_SRC_ALPHA,
                               gl.GL_ONE, gl.GL_ONE)
        gl.glEnable(gl.GL_BLEND)

        self._frames_rendered += 1
        self.canvas.ask_update()

    def _update_rectangle(self, _instance, _value):
        self._rectangle.pos = self.pos
        self._rectangle.size = self.size

    # ---------------------------------------------------------------- cleanup

    def on_parent(self, widget, parent):
        if getattr(self, '_initialised', False) and parent is None:
            eventlog.event('mpv_parent_none')
            self.close()

    def close(self):
        if self._closed:
            return
        self._closed = True
        eventlog.event('mpv_close_start')

        try:
            Clock.unschedule(self._render_watchdog)
        except Exception:  # pylint: disable=broad-exception-caught
            pass

        if self._render_ctx is not None:
            try:
                self._render_ctx.update_cb = None
                self._render_ctx.free()
            except Exception:  # pylint: disable=broad-exception-caught
                Logger.exception('MpvVideo: error freeing render context')
            self._render_ctx = None

        player = self._mpv
        self._mpv = None
        self._command_stop = True
        self._command_queue.put(None)
        if player is not None:
            # terminate() blocks while the decoder/VO tear down and the event
            # thread is joined, which would stall the UI (and can look like a
            # freeze). Do it on a background thread instead.
            eventlog.event('mpv_terminate_queued')
            _terminate_async(player)

        eventlog.event('mpv_close_done')
