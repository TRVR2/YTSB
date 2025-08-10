import asyncio
import os
import logging
import time
import json
import aiohttp
from pyytlounge import (
    YtLoungeApi,
    EventListener,
    NowPlayingEvent,
    PlaybackStateEvent
)

# ANSI color codes
COLOR_PROGRESS = "\033[38;5;197m"  # Pink progress
COLOR_REMAINING = "\033[38;5;236m"  # Dark gray remaining
COLOR_TIME = "\033[38;5;90m"       # Purple time
COLOR_SPONSOR = "\033[33m"         # Yellow sponsor segments
COLOR_SKIP = "\033[38;5;40m"       # Green skip notifications
COLOR_RESET = "\033[0m"

DEVICES_FILE = "devices.json"
AUTH_STATE_FILE = "auth_state.json"
SPONSORBLOCK_API = "https://sponsor.ajay.app/api/skipSegments"
PROGRESS_WIDTH = 40
SKIP_BUFFER = 0.5  # Skip 0.5 seconds before segment starts

class YouTubeTVListener(EventListener):
    def __init__(self):
        super().__init__()
        self.current_video_id = None
        self.current_time = 0
        self.duration = 0
        self.last_line_length = 0
        self.playback_state = "paused"
        self.last_displayed_time = -1
        self.last_manual_update = 0
        self.last_auto_update_time = 0
        self.playback_rate = 1.0
        self.sponsor_segments = []
        self.session = None
        self.skip_in_progress = False
        self.last_skip_time = 0

    async def initialize(self):
        self.session = aiohttp.ClientSession()

    async def fetch_sponsor_segments(self, video_id):
        if not self.session:
            await self.initialize()
            
        try:
            params = {
                "videoID": video_id,
                "categories": json.dumps(["sponsor", "selfpromo", "interaction"]),
            }
            async with self.session.get(SPONSORBLOCK_API, params=params) as response:
                if response.status == 200:
                    segments = await response.json()
                    self.sponsor_segments = sorted(
                        (seg["segment"][0], seg["segment"][1]) for seg in segments
                    )
                    logging.info(f"Loaded {len(self.sponsor_segments)} sponsor segments")
                else:
                    self.sponsor_segments = []
        except Exception as e:
            logging.warning(f"Failed to fetch sponsor segments: {e}")
            self.sponsor_segments = []

    def get_upcoming_sponsor_segment(self):
        """Check if we're approaching a sponsor segment with buffer"""
        if not self.sponsor_segments or self.skip_in_progress:
            return None
            
        current_time = self.current_time
        for start, end in self.sponsor_segments:
            # Skip if we're within SKIP_BUFFER seconds of segment start
            if start - SKIP_BUFFER <= current_time <= end:
                return (start, end)
        return None

    async def skip_sponsor_segment(self, api, segment):
        """Skip the entire sponsor segment"""
        if self.skip_in_progress or time.time() - self.last_skip_time < 5:
            return
            
        self.skip_in_progress = True
        start, end = segment
        
        # Skip to end of segment (plus small buffer)
        skip_to = end + 0.1
        
        if skip_to > self.duration:
            skip_to = self.duration - 1.0
            
        print(f"\n{COLOR_SKIP}⏩ Skipping sponsor segment ({self.format_time(start)} → {self.format_time(end)}){COLOR_RESET}")
        
        try:
            await api.seek_to(skip_to)
            self.current_time = skip_to
            self.last_skip_time = time.time()
        except Exception as e:
            logging.warning(f"Failed to skip segment: {e}")
        finally:
            self.skip_in_progress = False

    def format_time(self, seconds):
        """Convert seconds to M:SS format with color"""
        minutes, seconds = divmod(int(seconds), 60)
        return f"{COLOR_TIME}{minutes}:{seconds:02d}{COLOR_RESET}"

    def draw_progress(self):
        """Draw progress bar with sponsor segments highlighted"""
        if self.duration <= 0:
            return ""
            
        progress = min(1, max(0, self.current_time / self.duration))
        
        # Build the progress bar character by character
        bar = []
        for i in range(PROGRESS_WIDTH):
            segment_time = (i / PROGRESS_WIDTH) * self.duration
            next_segment_time = ((i + 1) / PROGRESS_WIDTH) * self.duration
            
            # Check if this character should be in a sponsor segment
            is_sponsor = any(
                start <= segment_time <= end or 
                start <= next_segment_time <= end or
                (segment_time <= start and next_segment_time >= end)
                for start, end in self.sponsor_segments
            )
            
            if i < int(progress * PROGRESS_WIDTH):
                # Progressed portion
                char = "━"
                if i == int(progress * PROGRESS_WIDTH) - 1 and 0 < progress < 1:
                    char = "╸"  # Current position indicator
                bar.append(f"{COLOR_SPONSOR if is_sponsor else COLOR_PROGRESS}{char}")
            else:
                # Remaining portion
                bar.append(f"{COLOR_SPONSOR if is_sponsor else COLOR_REMAINING}━")
        
        # Join all characters and add reset code
        progress_bar = COLOR_RESET.join(bar) + COLOR_RESET
        
        return f"{self.format_time(self.current_time)} {progress_bar} {self.format_time(self.duration)}"

    async def update_progress(self, api):
        """Update progress based on playback state and time elapsed"""
        while True:
            now = time.time()
            elapsed = now - self.last_auto_update_time
            
            if self.playback_state == "playing" and elapsed > 0:
                # Calculate how much time has passed in video
                video_time_elapsed = elapsed * self.playback_rate
                self.current_time = min(self.current_time + video_time_elapsed, self.duration)
                self.last_auto_update_time = now
                
                # Check for sponsor segments to skip
                upcoming_segment = self.get_upcoming_sponsor_segment()
                if upcoming_segment:
                    await self.skip_sponsor_segment(api, upcoming_segment)
                
                self.update_display()
            
            await asyncio.sleep(0.1)  # Update 10 times per second

    def update_display(self):
        """Update the progress display"""
        if int(self.current_time) != int(self.last_displayed_time):
            progress = self.draw_progress()
            if progress:
                print("\r" + " " * self.last_line_length + "\r", end="")
                print(progress, end="", flush=True)
                # Calculate length without color codes
                self.last_line_length = len(progress) - len(COLOR_PROGRESS)*PROGRESS_WIDTH - len(COLOR_REMAINING)*PROGRESS_WIDTH - len(COLOR_SPONSOR)*PROGRESS_WIDTH*2 - len(COLOR_TIME)*4 - len(COLOR_RESET)*(PROGRESS_WIDTH*2 + 4)
                self.last_displayed_time = self.current_time

    async def now_playing_changed(self, event: NowPlayingEvent) -> None:
        """Called when a new video starts playing"""
        if event.video_id and event.video_id != self.current_video_id:
            self.current_video_id = event.video_id
            self.current_time = event.current_time if event.current_time else 0
            self.duration = event.duration if event.duration else 0
            self.last_displayed_time = -1
            self.last_auto_update_time = time.time()
            self.skip_in_progress = False
            
            # Fetch sponsor segments for new video
            await self.fetch_sponsor_segments(self.current_video_id)
            
            video_url = f"https://www.youtube.com/watch?v={self.current_video_id}"
            print("\r" + " " * self.last_line_length + "\r", end="")
            print(f"🎬 Now playing: {video_url}")
            self.update_display()

    async def playback_state_changed(self, event: PlaybackStateEvent) -> None:
        """Called when playback state changes"""
        new_state = "playing" if event.state.name == "Playing" else "paused"
        
        # Handle manual seek
        if abs(event.current_time - self.current_time) > 1.0:
            self.current_time = event.current_time
            self.last_manual_update = time.time()
        
        self.playback_state = new_state
        self.current_time = event.current_time
        self.duration = event.duration
        self.last_auto_update_time = time.time()
        self.update_display()

    async def playback_speed_changed(self, event) -> None:
        """Called when playback speed changes"""
        self.playback_rate = event.playback_speed
        self.last_auto_update_time = time.time()

    async def close(self):
        """Clean up resources"""
        if self.session:
            await self.session.close()
            self.session = None

def load_devices():
    """Load device names and IDs"""
    if not os.path.exists(DEVICES_FILE):
        return {}
    
    try:
        with open(DEVICES_FILE) as f:
            return json.load(f)
    except:
        return {}

def save_devices(devices):
    """Save device names and IDs"""
    with open(DEVICES_FILE, 'w') as f:
        json.dump(devices, f)

def load_auth_state(device_id):
    """Load auth state for specific device"""
    if not os.path.exists(AUTH_STATE_FILE):
        return None
    
    try:
        with open(AUTH_STATE_FILE) as f:
            auth_states = json.load(f)
            return auth_states.get(device_id)
    except:
        return None

def save_auth_state(device_id, auth_state):
    """Save auth state for device"""
    auth_states = {}
    if os.path.exists(AUTH_STATE_FILE):
        try:
            with open(AUTH_STATE_FILE) as f:
                auth_states = json.load(f)
        except:
            pass
    
    auth_states[device_id] = auth_state
    with open(AUTH_STATE_FILE, 'w') as f:
        json.dump(auth_states, f)

async def pair_new_device():
    """Pair with new device"""
    print("\nSetting up new YouTube TV connection")
    
    # Get device name
    while True:
        name = input("Enter name for this TV (e.g. 'Living Room'): ").strip()
        if name:
            break
        print("Please enter a valid name")

    # Get pairing code
    async with YtLoungeApi(name) as api:
        while True:
            code = input("\nEnter 12-digit code from TV (or 'q' to cancel): ").strip()
            if code.lower() == 'q':
                return None, None
                
            code = code.replace(" ", "")
            if len(code) != 12 or not code.isdigit():
                print("Invalid code - must be 12 digits")
                continue
                
            try:
                if await api.pair(code):
                    auth_state = api.auth.serialize()
                    device_id = auth_state.get('screenId')
                    return device_id, auth_state, name
                print("Pairing failed, please try again")
            except Exception as e:
                print(f"Pairing error: {str(e)}")
                return None, None, None

async def select_device():
    """Show device selection menu"""
    devices = load_devices()
    
    if not devices:
        print("No saved devices found.")
        device_id, auth_state, name = await pair_new_device()
        if device_id:
            devices[device_id] = name
            save_devices(devices)
            save_auth_state(device_id, auth_state)
            return device_id, auth_state
        return None, None
    
    print("\nSaved Devices:")
    device_list = list(devices.items())
    for i, (device_id, name) in enumerate(device_list, 1):
        print(f"{i}. {name}")
    
    print(f"{len(device_list)+1}. Add new device")
    print(f"{len(device_list)+2}. Remove all devices")
    
    while True:
        choice = input(f"\nSelect device (1-{len(device_list)+2}): ")
        
        if choice.isdigit():
            choice = int(choice)
            if 1 <= choice <= len(device_list):
                device_id, name = device_list[choice-1]
                auth_state = load_auth_state(device_id)
                if auth_state:
                    return device_id, auth_state
                print("Error loading device auth")
            elif choice == len(device_list)+1:
                device_id, auth_state, name = await pair_new_device()
                if device_id:
                    devices[device_id] = name
                    save_devices(devices)
                    save_auth_state(device_id, auth_state)
                    return device_id, auth_state
            elif choice == len(device_list)+2:
                os.remove(DEVICES_FILE)
                os.remove(AUTH_STATE_FILE)
                print("All devices removed")
                return None, None
        
        print("Invalid choice")

async def connect_and_monitor():
    """Main application flow"""
    listener = YouTubeTVListener()
    await listener.initialize()
    
    try:
        device_id, auth_state = await select_device()
        if not device_id:
            return
            
        async with YtLoungeApi('SponsorSkip', listener) as api:
            api.load_auth_state(auth_state)
            
            # Start monitoring
            monitor_task = asyncio.create_task(listener.update_progress(api))
            
            device_name = load_devices().get(device_id, "YouTube TV")
            print(f"\nConnecting to {device_name}...")
            if not await api.connect():
                monitor_task.cancel()
                print("Connection failed")
                return
            
            print(f"Connected! Monitoring {api.screen_name} (Press Ctrl+C to stop)")
            
            try:
                await api.subscribe()
            except (KeyboardInterrupt, asyncio.CancelledError):
                print("\nStopping...")
            finally:
                monitor_task.cancel()
                await api.disconnect()
                print("\r" + " " * listener.last_line_length + "\r", end="")
    finally:
        await listener.close()

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    try:
        asyncio.run(connect_and_monitor())
    except KeyboardInterrupt:
        print("\nClosed")