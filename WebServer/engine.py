# rgb_control.py
import atexit
import subprocess
from pathlib import Path
from gpiozero import RGBLED
from gpiozero.pins.lgpio import LGPIOFactory
 
AUDIO_DEVICE = "plughw:CARD=MS,DEV=0"
ENGINE_SOUND = Path(__file__).with_name("engine_start.wav")
 
COLORS = {
    "red": (1.0, 0.0, 0.0),
    "green": (0.0, 1.0, 0.0),
    "orange": (1.0, 0.15, 0.0),
    "blue": (0.0, 0.0, 1.0),
    "purple": (0.5, 0.0, 1.0),
    "white": (1.0, 1.0, 1.0),
}
 
RGB_COMMANDS = ["off", *COLORS, "engine_orange", "engine_blue", "engine_white"]
 
BRIGHTNESS = 0.6  # Общая яркость: от 0.0 до 1.0.
 
# BCM-номера. У каждого светодиода свои три пина, и пины не должны повторяться.
LED_PINS = [
    {"red": 5, "green": 26, "blue": 22},   # LED 1
    {"red": 12, "green": 6, "blue": 16},   # LED 2
]
 
_leds = []
_factory = None

 
def validate_rgb(command):
    """Проверить команду без включения GPIO."""
    if command is None:
        return None
    if not isinstance(command, str) or command not in RGB_COMMANDS:
        raise ValueError("Unsupported RGB command")
    return command
 
 
def _get_leds():
    """GPIO открываются только при первой команде света."""
    global _factory
    if not _leds:
        if _factory is None:
            _factory = LGPIOFactory()
        for pins in LED_PINS:
            _leds.append(RGBLED(**pins, active_high=True,
                                initial_value=(0, 0, 0), pin_factory=_factory))
    return _leds
 
 
def play_engine_sound():
    if not ENGINE_SOUND.is_file():
        raise FileNotFoundError(f"Engine file not found: {ENGINE_SOUND}")
    subprocess.run(
        ["aplay", "-q", "-D", AUDIO_DEVICE, str(ENGINE_SOUND)],
        stdin=subprocess.DEVNULL,
        check=True,
        timeout=26,
    )
 
 
def apply_rgb(command):
    """Управляет светом и воспроизводит звук запуска."""
    command = validate_rgb(command)
    if command is None:
        return ""
 
    if command == "off":
        for led in _leds:
            led.off()
        return "Engine lights off."
 
    engine_mode = command.startswith("engine_")
    color_name = command.removeprefix("engine_")
    color = tuple(v * BRIGHTNESS for v in COLORS[color_name])
    leds = _get_leds()
 
    if engine_mode:
        # Световая анимация работает в фоне на обоих светодиодах.
        for led in leds:
            led.blink(
                on_time=0.03,
                off_time=0.03,
                fade_in_time=0.15,
                fade_out_time=0.22,
                on_color=color,
                off_color=tuple(v * 0.85 for v in color),
                background=True,
            )
        try:
            play_engine_sound()
        except (OSError, subprocess.SubprocessError) as error:
            print(f"Engine sound error: {error}", flush=True)
            return (f"Engine lights activated in {color_name}, "
                    "but the startup sound could not be played.")
        return f"Engine startup complete. Lights set to {color_name}."
 
    # Обычная смена цвета без звука зажигания.
    for led in leds:
        led.off()        # останавливаем мигание, если оно шло
        led.color = color
    return f"Light set to {color_name}."
 
 
def close_rgb():
    global _factory
    for led in _leds:
        led.off()
        led.close()
    _leds.clear()
    if _factory is not None:
        _factory.close()
        _factory = None
 
 
atexit.register(close_rgb)
 
 
if __name__ == "__main__":
    try:
        print(apply_rgb("engine_blue"))
        input("Press Enter to switch off...")
    finally:
        close_rgb()
 