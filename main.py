import utilities.loghandler

import os
os.environ['KIVY_WINDOW'] = 'sdl2'
import kivy
kivy.require('2.0.0')

from kivy.config import Config
Config.set('kivy', 'exit_on_escape', 0)
Config.set('input', 'mouse', 'mouse,multitouch_on_demand')

from kivy.app import App
from kivy.uix.screenmanager import ScreenManager, NoTransition
from kivy.metrics import Metrics
from kivy.core.window import Window

from models.data import Data

from utilities import mpv_thumbnail
from utilities import window_chrome
from utilities import eventlog

from views.thumbnail_view import thumbnail_view
from views.image_view import image_view
from views.image_editor import image_editor

from widgets.mpv_video import wait_for_terminations

from kivy.logger import Logger, LOG_LEVELS
from kivy.clock import Clock

import sys
import threading
import time

# Set in command line (and launch.json) with --log parameter
for argument in sys.argv:
    if argument.startswith('--log'):
        argument_value = argument[6:]
        Logger.setLevel(LOG_LEVELS[argument_value]) # trace, debug, info, warning, error, critical

# Capture uncaught exceptions (main thread and worker threads) in the event log.
eventlog.install_excepthooks()

class fmb_app(App):
    def __init__(self, **kwargs):
        super(fmb_app, self).__init__(**kwargs)

        self.closing = False
        self._stopped = False
        self.thumbnail_view: thumbnail_view
        self.image_view: image_view
        self.image_editor: image_editor
        self.app_title = 'Folder Media Browser'
        self.data: Data

    def build(self):
        self.title = self.app_title

        Window.clearcolor = (0.118, 0.118, 0.118, 1)

        self.maximized = False

        Window.bind(on_request_close=self.window_request_close)
        Window.bind(on_maximize=self.on_maximize)
        Window.bind(on_minimize=self.on_minimize)
        Window.bind(on_restore=self.on_restore)        

        self.data = Data()
        
        self.screenManager = ScreenManager()
        self.screenManager.transition = NoTransition()

        self.thumbnail_view = thumbnail_view(name='thumbnail_view')
        self.screenManager.add_widget(self.thumbnail_view)
        
        self.image_view = image_view(name='image_view')
        self.screenManager.add_widget(self.image_view)

        self.image_editor = image_editor(name='image_editor')                
        self.screenManager.add_widget(self.image_editor)

        return self.screenManager        

    def on_start(self):
        eventlog.event('app_start', pid=os.getpid(), kivy=kivy.__version__)
        eventlog.start_watchdog(stall_seconds=5.0)
        Clock.schedule_interval(self.heartbeat, 2.0)
        self.restore_window_position()
        # Match the window title bar to the left folder panel (Windows 11 only).
        window_chrome.set_title_bar_colour(0x252526, 0xFFFFFF)

    def heartbeat(self, _dt):
        video = self.image_view.current_video if self.image_view else None
        if video is not None:
            eventlog.heartbeat(frames=video._frames_rendered, pos=round(video.position, 2),
                               dur=round(video.duration, 2), state=video.state)
        else:
            eventlog.heartbeat()

    def on_stop(self):
        if self._stopped:
            return
        self._stopped = True

        eventlog.event('app_stop')

        # If tearing down libmpv wedges (e.g. a stalled video output), force the
        # process to exit rather than leaving the window frozen. Settings have
        # already been saved in window_request_close().
        def force_exit():
            time.sleep(6)
            eventlog.event('force_exit')
            os._exit(0)

        threading.Thread(target=force_exit, name='ForceExit', daemon=True).start()

        self.closing = True
        self.image_view.close()
        wait_for_terminations()
        mpv_thumbnail.shutdown()
        eventlog.event('app_stopped')
        eventlog.shutdown()

    def on_maximize(self, *largs):
        self.maximized = True

    def on_minimize(self, *largs):
        self.maximized = True

    def on_restore(self, *largs):
        self.maximized = False

    def window_request_close(self, win):                
        eventlog.event('window_request_close')
        self.store_window_position()    
        return False
    
    def store_window_position(self):
        # Window.size is automatically adjusted for density, must divide by density when saving size        
        window_position = self.data.window_position
        window_position['width'] = int(Window.size[0]/Metrics.density)
        window_position['height'] = int(Window.size[1]/Metrics.density)
        window_position['top'] = Window.top
        window_position['left'] = Window.left        
        window_position['maximised'] = self.maximized

        self.data.save()
        
    def restore_window_position(self):
        window_position = self.data.window_position       
        width = window_position.get('width', 800)
        height = window_position.get('height', 600)
        Window.size = (int(width), int(height))
        Window.top = int(window_position.get('top', 40))
        Window.left = int(window_position.get('left', 40))

        if window_position.get('maximised', False):
            Window.maximize()

if __name__ == '__main__':
    fmb_app().run()