import os
import threading

from kivy.app import App
from kivy.lang import Builder
from kivy.uix.screenmanager import Screen
from kivy.graphics.texture import Texture # pylint: disable=no-name-in-module
from kivy.uix.image import Image
from kivy.uix.button import Button
from kivy.uix.dropdown import DropDown
from kivy.metrics import sp
from kivy.core.window import Window, Keyboard
from kivy.animation import Animation
from kivy.clock import Clock
from kivy.logger import Logger
from PIL import Image as PILImage

from models.data import Data

from widgets.mpv_video import MpvVideo
from utilities import exifhandler
from utilities import ffmpeg_tools
from utilities import eventlog

Builder.load_file('views/image_view.kv')

SPEED_OPTIONS = [0.5, 1.0, 1.5, 2.0, 4.0, 8.0]

class image_view(Screen):
    def __init__(self, **kwargs):
        super(image_view, self).__init__(**kwargs)

        # import here to avoid circular reference and allow type safety
        from main import fmb_app # pylint: disable=import-outside-toplevel

        self.app: fmb_app = App.get_running_app()
        self.data: Data = self.app.data # pylint: disable=no-member

        self.current_video = None
        self.currentFrameRate = None
        self.no_back = False

        self.seeked_frames = 0
        self.restart_position = None
        self.pending_video_state = None

        self.video_trim_start = 0
        self.video_trim_start_fraction = 0.0

        Window.bind(on_resize=self.on_window_resize)
        Window.bind(on_key_down=self.on_key_down)
        Window.bind(on_key_up=self.on_key_up)
        Window.bind(mouse_pos=self.on_mouse_pos)

        self.setup_buttons()
        self.setup_speed_dropdown()
        self.update_proxy_button()

        fade_in_duration = 0.5
        fade_out_duration = 1.0
        fade_timout_duration = 3.0
        self.fade_in_animation = Animation(opacity=0.8, duration=fade_in_duration)
        self.fade_out_animation = Animation(opacity=0, duration=fade_out_duration)
        self.fade_out_trigger = Clock.create_trigger(self.on_fade_out_trigger, timeout=fade_timout_duration, interval=False, release_ref=False)

        toast_fade_in_duration = 0.2
        toast_fade_out_duration = 1.0
        toast_fade_timout_duration = 3.0
        self.toast_fade_in_animation = Animation(opacity=1.0, duration=toast_fade_in_duration)
        self.toast_fade_out_animation = Animation(opacity=0, duration=toast_fade_out_duration)
        self.toast_fade_out_trigger = Clock.create_trigger(self.on_toast_fade_out_trigger, timeout=toast_fade_timout_duration, interval=False, release_ref=False)

    # Reload the Image on resize to scale to fit.
    def on_window_resize(self, window, width, height):
        if self.current_video == None:
            self.loadMedia()

    def on_enter(self):
        self.loadMedia()
        self.update_proxy_button()
        self.fade_in_overlay()

    def loadMedia(self):
        if self.app.thumbnail_view.currentFile:
            current_file = self.app.thumbnail_view.currentFile
            eventlog.event('load_media', file=current_file.path, use_proxy=self.app.data.useProxy)

            parts = os.path.splitext(current_file.path)
            if len(parts) == 2:
                extension = parts[1].lower()

                if extension in self.app.data.imageTypes:
                    self.showImage(current_file.path)
                elif extension in self.app.data.videoTypes:
                    self.show_video(self.video_source_path(current_file))

    def video_source_path(self, media_file):
        if self.app.data.useProxy:
            return media_file.proxy_or_path
        return media_file.path


    def showImage(self, path):
        self.ids.video_controls.opacity = 0
        self.ids.edit_button.opacity = 1

        self.stop_current_video()
        self.clear_image_widget()

        try:
            self._add_image(path)
        except Exception: # pylint: disable=broad-exception-caught
            Logger.exception(f'showImage failed: {path}')
            eventlog.event('show_image_error', path=path)

    def _add_image(self, path):
        image_grid = self.ids.image_grid

        #startTime = time.process_time()

        pilImage = PILImage.open(path)

        orientation = exifhandler.get_orientation(pilImage)

        if orientation in (6, 8):
            height, width = pilImage.size
        else:
            width, height = pilImage.size

        ratio = width / height

        displayWidth = image_grid.size[0]
        displayHeight = image_grid.size[1]
        displayRatio = displayWidth / displayHeight

        if ratio > displayRatio:
            newWidth = int(displayWidth)
            newHeight = int(displayWidth / ratio)
        else:
            newHeight = int(displayHeight)
            newWidth = int(displayHeight * ratio)

        pilImage.draft("RGB", (newWidth, newHeight))
        #pilImage.resize((newWidth, newHeight), PILImage.BICUBIC)

        pilImage = exifhandler.auto_rotate_image(pilImage)

        pilImage = pilImage.convert('RGBA')
        bytes = pilImage.tobytes()
        texture = Texture.create(size = pilImage.size)
        texture.blit_buffer(bytes, colorfmt='rgba', bufferfmt='ubyte')
        texture.flip_vertical()

        image = Image()
        image.texture = texture

        #endTime = time.process_time()
        #print(endTime - startTime)

        #image.fit_mode = 'contain'
        image_grid.add_widget(image)

    def show_video(self, path, restart=False):

        Logger.info(f'show_video {path}')
        reusing = not restart and self.current_video != None
        eventlog.event('show_video', path=path, restart=restart, reusing=reusing)

        if reusing:
            video = self.current_video
        else:
            self.stop_current_video()
            self.clear_image_widget()
            image_grid = self.ids.image_grid

            video = MpvVideo()
            image_grid.add_widget(video)
            video.bind(position=self.on_position_change) # pylint: disable=no-member
            video.bind(duration=self.on_duration_change) # pylint: disable=no-member
            video.bind(state=self.on_state_change) # pylint: disable=no-member
            video.bind(loaded=self.on_loaded) # pylint: disable=no-member
            video.bind(speed=self.on_speed_change) # pylint: disable=no-member
            self.current_video = video

        try:
            # Reuse: switch the file in place with loadfile(replace) instead of
            # stopping/unloading first. Fewer synchronous libmpv commands means
            # fewer chances to race when swapping quickly between videos.
            if video.source == path:
                video.load(path)
            else:
                video.source = path

            self.set_video_trim_start(0)

            self.ids.edit_button.opacity = 0
            self.ids.video_controls.opacity = 1

            video.state = self.pending_video_state or 'play'
            self.pending_video_state = None
            self.on_speed_change(video, video.speed)
        except Exception: # pylint: disable=broad-exception-caught
            Logger.exception('Error Playing Video')
            eventlog.event('show_video_error', path=path)

    def clear_image_widget(self):
        eventlog.event('clear_image_widget')
        image_grid = self.ids.image_grid
        image_grid.clear_widgets()
        self.current_video = None

    def stop_current_video(self):
        if self.current_video != None:
            eventlog.event('stop_current_video')
            self.current_video.state = 'stop'
            self.current_video.unload()

    def clear_image(self):
        eventlog.event('clear_image')
        self.current_video = None
        image_grid = self.ids.image_grid
        image_grid.clear_widgets()

    def go_back(self):
        eventlog.event('go_back')
        if self.no_back:
            self.no_back = False
        else:
            Window.show_cursor = True

            self.stop_current_video()
            # Keep the video widget (and its render context) alive when leaving
            # the view. Freeing the render context here can block for a long
            # time, especially with high frame-rate footage; it is cheap to
            # reuse the player next time and only free on app exit.

            self.manager.transition.direction = 'right'
            self.manager.current = 'thumbnail_view'

        return True

    def change_image(self, offset):
        eventlog.event('change_image', offset=offset)
        if self.app.thumbnail_view.change_image(offset):
            self.loadMedia()

    def previous_image(self):
        self.change_image(1)
        return True

    def next_image(self):
        self.change_image(-1)
        return True

    def toggle_play_pause(self):
        if self.current_video:
            video = self.current_video
            if video.state == 'play':
                newstate = 'pause'
            else:
                newstate = 'play'

            Logger.info('Play/Pause ' + video.state + ' to ' + newstate)

            self.set_video_state(newstate)
            video.state = newstate

            return True

        return False

    def set_video_state(self, state):
        if self.current_video:
            self.current_video.state = state

    def restart_video(self, resume):
        if self.current_video:
            self.seeked_frames = 0

            video = self.current_video

            self.restart_position = video.position / video.duration

            path = self.video_source_path(self.app.thumbnail_view.currentFile) # pylint: disable=no-member
            self.show_video(path, True)

    def on_loaded(self, object, value):
        if value and self.current_video and self.restart_position != None:
            restart_position = self.restart_position
            self.restart_position = None

            Logger.info(f'on_loaded: resuming at {restart_position:.4f}')
            self.current_video.seek(restart_position, precise = True)

    def edit_image(self):
        if not self.current_video:
            Window.show_cursor = True

            self.stop_current_video()
            self.clear_image()

            self.manager.transition.direction = 'left'
            self.manager.current = 'image_editor'

            return True

        return False

    def delete(self):
        self.app.thumbnail_view.delete_current()
        self.loadMedia()

    def video_seek_by_seconds(self, seconds):
        if self.current_video:
            video = self.current_video
            duration = video.duration
            position = video.position

            if not duration:
                return

            newPosition = position + seconds

            if newPosition < 0:
                newPosition = 0
            elif newPosition > duration:
                newPosition = duration

            if newPosition < duration:
                newPositionPercent = newPosition / duration
            else:
                newPositionPercent = 1

            Logger.info(f'Seek by {seconds:.2f}, Current {position:.2f} ({position / duration * 100:.2f}), New {newPosition:.2f} ({newPositionPercent * 100:.2f})')

            if abs(newPosition - position) > 0.1:
                if video.state in ('stop'):
                    video.state = 'play'

                video.seek(newPositionPercent, precise = False)

    def videoNextFrame(self):
        if self.current_video:
            video = self.current_video
            if video.state == 'pause':
                video.frame_step()
                self.seeked_frames += 1

    def videoPrevFrame(self):
        if self.current_video:
            video = self.current_video
            if video.state == 'pause':
                video.frame_back_step()
                self.seeked_frames += 1

    def video_extract_frame(self):
        if self.current_video:
            video = self.current_video
            duration = video.duration
            position = video.position

            Logger.info(f'Extract Frame {position}')
            if video.state == 'pause' and duration:
                self.show_toast('Saving Video Frame')

                path = self.app.thumbnail_view.currentFile.path # pylint: disable=no-member
                parts = os.path.splitext(path)

                suffixNumber = 1
                while (True):
                    frame_path = parts[0] + ' ' + str(suffixNumber) + '.jpg'
                    if not os.path.exists(frame_path):
                        break
                    suffixNumber = suffixNumber + 1

                fraction = position / duration
                thread = threading.Thread(target=lambda: self.video_extract_frame_thread(path, frame_path, fraction))
                thread.start()
                

    def video_extract_frame_thread(self, path, frame_path, fraction):
        # Map the position from whatever is playing (proxy or original) to the
        # original file before extracting a full resolution frame.
        position = fraction * ffmpeg_tools.duration(path)
        ffmpeg_tools.extract_frame(path, frame_path, position)        
        self.app.thumbnail_view.insert_thumbnail(frame_path)   

    def set_video_trim_start(self, fraction):
        self.video_trim_start_fraction = fraction
        Logger.info(f'Set video_trim_start to {self.video_trim_start_fraction:.4f}')

    def video_set_trim_start(self):
        if self.current_video and self.current_video.position is not None and self.current_video.duration:
            self.show_toast('Set Trim Start Position')
            self.set_video_trim_start(self.current_video.position / self.current_video.duration)

    def video_trim(self):
        if self.current_video and self.current_video.duration:
            end_fraction = self.current_video.position / self.current_video.duration
            Logger.info(f'Trim video from {self.video_trim_start_fraction:.4f} to {end_fraction:.4f}')
            eventlog.event('trim_start', start=self.video_trim_start_fraction, end=end_fraction,
                           file=self.app.thumbnail_view.currentFile.path)
            self.start_saving_indicator()
            self.video_extract_section(self.video_trim_start_fraction, end_fraction)

    def video_restart(self):
        if self.current_video:
            self.current_video.seek(0, precise = False)

    def video_extract_section(self, start_fraction, end_fraction):
        if self.current_video:
            media_file = self.app.thumbnail_view.currentFile # pylint: disable=no-member

            thread = threading.Thread(target=lambda: self.video_extract_section_thread(media_file, start_fraction, end_fraction))
            thread.start()

    def video_extract_section_thread(self, media_file, start_fraction, end_fraction):
        source = media_file.path
        proxy = media_file.proxy_path

        parts = os.path.splitext(source)
        extension = parts[1]
        proxy_extension = os.path.splitext(proxy)[1] if proxy else None

        suffixNumber = 1
        while (True):
            target = parts[0] + ' ' + str(suffixNumber) + extension
            target_proxy = (parts[0] + ' ' + str(suffixNumber) + proxy_extension) if proxy else None
            if not os.path.exists(target) and (not target_proxy or not os.path.exists(target_proxy)):
                break
            suffixNumber = suffixNumber + 1

        Logger.info(f'Trim {source} from {start_fraction:.4f} to {end_fraction:.4f} -> {target}')
        eventlog.event('trim_thread_start', source=source, target=target, proxy=proxy)

        succeeded = True

        file_count = 2 if proxy else 1

        source_duration = ffmpeg_tools.duration(source)
        if not ffmpeg_tools.trim(source, target, start_fraction * source_duration, end_fraction * source_duration,
                                 progress=lambda fraction: self._trim_progress(0, file_count, fraction)):
            succeeded = False

        if proxy:
            proxy_duration = ffmpeg_tools.duration(proxy)
            Logger.info(f'Trim proxy {proxy} from {start_fraction:.4f} to {end_fraction:.4f} -> {target_proxy}')
            if not ffmpeg_tools.trim(proxy, target_proxy, start_fraction * proxy_duration, end_fraction * proxy_duration,
                                     progress=lambda fraction: self._trim_progress(1, file_count, fraction)):
                succeeded = False

        if succeeded:
            Logger.info(f'Trim completed -> {target}')
            self.app.thumbnail_view.insert_thumbnail(target)
        else:
            Logger.error(f'Trim failed -> {target}')

        eventlog.event('trim_thread_done', target=target, success=succeeded)
        Clock.schedule_once(lambda dt: self.on_trim_finished(succeeded), 0)

    def start_saving_indicator(self, text='Saving ...'):
        self.ids.saving_label.text = text
        self.ids.saving_label.opacity = 1.0

    def _set_saving_text(self, text):
        self.ids.saving_label.text = text

    def _trim_progress(self, index, total, fraction):
        percent = int(max(0.0, min(1.0, (index + fraction) / total)) * 100)
        Clock.schedule_once(lambda dt: self._set_saving_text(f'Saving {percent}%'), 0)

    def stop_saving_indicator(self):
        self.ids.saving_label.opacity = 0

    def on_trim_finished(self, succeeded):
        self.stop_saving_indicator()
        self.show_toast('Trimmed Video Saved' if succeeded else 'Trim Failed')

    def on_position_change(self, instance, value):
        if self.current_video and self.current_video.duration:
            progress = self.ids.progress
            progress.value = value / self.current_video.duration * progress.max

    def on_duration_change(self, instance, value):
        pass #print('The duration of the video is', value)

    def on_state_change(self, instance, value):
        if self.current_video and value == 'play':
            self.ids.play_pause_button.source = 'images\\pause.png'
        else:
            self.ids.play_pause_button.source = 'images\\play.png'

    def fade_out_overlay(self):
        if self.manager.current == 'image_view' and self.ids.overlay.opacity > 0 and not self.fade_out_animation.have_properties_to_animate(self.ids.overlay):
            self.fade_in_animation.cancel(self.ids.overlay)
            self.fade_out_animation.start(self.ids.overlay)
            Window.show_cursor = False

    def fade_in_overlay(self):
        self.start_overlay_timeout()
        if self.ids.overlay.opacity < 0.8 and not self.fade_in_animation.have_properties_to_animate(self.ids.overlay):
            self.fade_out_animation.cancel(self.ids.overlay)
            self.fade_in_animation.start(self.ids.overlay)
            Window.show_cursor = True

    def start_overlay_timeout(self):
        self.fade_out_trigger.cancel()
        self.fade_out_trigger()

    def on_fade_out_trigger(self, *args):
        self.fade_out_overlay()

    def on_mouse_pos(self, *args):
        self.fade_in_overlay()

    def setup_buttons(self):
        self.buttons = [(self.ids.back_button, self.go_back)
            , (self.ids.previous_button, self.previous_image)
            , (self.ids.next_button, self.next_image)
            , (self.ids.full_screen_button, self.toggle_full_screen)
            , (self.ids.play_pause_button, self.toggle_play_pause)
            , (self.ids.speed_button, self.open_speed_menu)
            , (self.ids.proxy_button, self.toggle_proxy)
            , (self.ids.edit_button, self.edit_image)]

    def setup_speed_dropdown(self):
        self.speed_dropdown = DropDown(auto_width=False, width=sp(64))
        for speed in SPEED_OPTIONS:
            button = Button(text=f'{speed:.1f}x', size_hint_y=None, height=sp(30),
                            background_normal='', background_down='',
                            background_color=(0.2, 0.2, 0.2, 1))
            button.bind(on_release=lambda instance, value=speed: self.speed_dropdown.select(value))
            self.speed_dropdown.add_widget(button)
        self.speed_dropdown.bind(on_select=self.on_speed_selected)

    def on_speed_selected(self, dropdown, speed):
        self.set_video_speed(speed)

    def set_video_speed(self, speed):
        if self.current_video:
            self.current_video.speed = float(speed)
            self.show_toast(f'Speed {speed:.1f}x')

    def on_speed_change(self, instance, value):
        self.ids.speed_label.text = f'{value:.1f}x'

    def open_speed_menu(self):
        self.speed_dropdown.open(self.ids.speed_button)
        return True


    def update_proxy_button(self):
        if self.app.data.useProxy:
            self.ids.proxy_button.source = 'images\\proxy-on.png'
        else:
            self.ids.proxy_button.source = 'images\\proxy-off.png'

    def toggle_proxy(self):
        current_file = self.app.thumbnail_view.currentFile
        previous_path = self.video_source_path(current_file) if current_file else None

        self.app.data.useProxy = not self.app.data.useProxy
        self.app.data.save()
        self.update_proxy_button()
        self.show_toast('Use Proxy ' + ('On' if self.app.data.useProxy else 'Off'))

        source_path = self.video_source_path(current_file) if current_file else None

        # Only reload if the toggle actually selects a different file, and
        # resume from the same relative position so playback does not restart.
        if self.current_video and source_path and source_path != previous_path:
            if self.current_video.duration:
                self.restart_position = self.current_video.position / self.current_video.duration
                Logger.info(f'toggle_proxy: resuming from {self.restart_position:.4f}')
            self.pending_video_state = 'play' if self.current_video.state == 'play' else 'pause'
            self.loadMedia()

        return True


    def on_touch_down(self, touch):
        self.fade_in_overlay()

    def on_touch_up(self, touch):
        touch.push()
        try:
            touch.apply_transform_2d(self.to_local)

            progress = self.ids.progress
            if self.current_video and progress.collide_point(*touch.pos):
                touch.apply_transform_2d(progress.to_local)
                position = touch.pos[0] / progress.width
                self.seek_to_position(position)

                return True
            else:
                for (button, callback) in self.buttons:
                    if button.collide_point(*touch.pos):
                        if callback():
                            return True

                return False
        finally:
            touch.pop()

    def on_key_down(self, window, keycode, text, modifiers, x):
        if self.manager.current == self.name:
            #print('image_view Key Down: ' + str(keycode))
            # Navigation
            if keycode == Keyboard.keycodes['escape']:
                self.go_back()
            elif keycode in [Keyboard.keycodes['left'], Keyboard.keycodes['numpad4']]:
                self.change_image(1)
            elif keycode in [Keyboard.keycodes['right'], Keyboard.keycodes['numpad6']]:
                self.change_image(-1)
            elif keycode in [Keyboard.keycodes['home']]:
                if self.current_video:
                    self.videoPrevFrame()
                else:
                    self.change_image(1000000) # Big number will stop at the first image (highest index).
            elif keycode in [Keyboard.keycodes['end']]:
                self.change_image(-1000000) # Big negative number will stop at the last image (0 index).
            elif keycode in [Keyboard.keycodes['delete'], Keyboard.keycodes['numpaddecimal']]:
                self.delete()
            # Video Controls
            elif keycode in [Keyboard.keycodes['spacebar'], Keyboard.keycodes['p'], Keyboard.keycodes['numpad2']]:
                self.toggle_play_pause()
            elif keycode in [Keyboard.keycodes[','], Keyboard.keycodes['numpad1']]:
                self.video_seek_by_seconds(-5)
            elif keycode in [Keyboard.keycodes['.'], Keyboard.keycodes['numpad3']]:
                self.video_seek_by_seconds(10)
            elif keycode in [Keyboard.keycodes[';'], Keyboard.keycodes['numpad7']]:
                self.videoPrevFrame()
            elif keycode in [Keyboard.keycodes['\''], Keyboard.keycodes['numpad9'], Keyboard.keycodes['pageup']]:
                self.videoNextFrame()
            elif keycode in [Keyboard.keycodes['f']]:
                self.video_extract_frame()
            elif keycode in [Keyboard.keycodes['s']]:
                self.video_set_trim_start()
            elif keycode in [Keyboard.keycodes['t']]:
                self.video_trim()
            elif keycode in [Keyboard.keycodes['r']]:
                self.video_restart()
            elif keycode == Keyboard.keycodes['f8']:
                self.toggle_video_speed(8)
            elif keycode == Keyboard.keycodes['f11']:
                self.toggle_full_screen()

            return True

        return False

    def on_key_up(self, window, keycode, text):
        pass
        #if self.manager.current == self.name:
        #    print('ImagveView Key Up: ' + str(keycode))

    def toggle_full_screen(self):
        if Window.fullscreen == False:
            Window.fullscreen = 'auto'
            self.ids.full_screen_button.source = 'images\\fullscreen-exit.png'
        else:
            Window.fullscreen = False
            self.ids.full_screen_button.source = 'images\\fullscreen.png'

        return True

    def seek_to_position(self, position):
        if self.current_video:
            if self.current_video.state not in ['play', 'pause']:
                self.toggle_play_pause()
            self.current_video.seek(position, False)

            return True

        return False
    
    def toggle_video_speed(self, speed):
        if self.current_video:
            new_speed = 1.0 if self.current_video.speed != 1.0 else float(speed)
            self.set_video_speed(new_speed)
            return True

        return False

    def close(self):
        self.stop_current_video()
        self.clear_image()    

    def show_toast(self, text):
        self.toast_fade_out_trigger.cancel()

        toast_label = self.ids.toast_label
        toast_label.text = text

        self.toast_fade_in_animation.start(self.ids.toast)
        self.toast_fade_out_trigger()

    def on_toast_fade_out_trigger(self, *args):
        self.toast_fade_out_animation.start(self.ids.toast)

