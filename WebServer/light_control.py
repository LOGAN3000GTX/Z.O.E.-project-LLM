
import engine as R
 
# Russian stem -> command name in rgb_control.COLORS
COLOR_WORDS = (
    ("красн", "red"),
    ("зелен", "green"),
    ("син", "blue"),
    ("оранж", "orange"),
    ("фиолет", "purple"),
    ("бел", "white"),
    ("red", "red"),
    ("green", "green"),
    ("blue", "blue"),
    ("orange", "orange"),
    ("purple", "purple"),
    ("white", "white"),
)
 
OFF_WORDS = ("выключ", "погаси", "гаси", "off")
LIGHT_WORDS = ("свет", "цвет", "подсвет", "лампа", "light", "color", "colour")
ENGINE_WORDS = ("двигател", "запуск", "engine", "startup")
 
 
def parse_light(text):
    """Return an rgb_control command, or None if the message is not a light order."""
    lowered = text.lower()
    if any(word in lowered for word in OFF_WORDS) and any(word in lowered for word in LIGHT_WORDS + ENGINE_WORDS):
        return "off"
    color = next((name for stem, name in COLOR_WORDS if stem in lowered), None)
    if color is None:
        return None
    if any(word in lowered for word in ENGINE_WORDS):
        return f"engine_{color}"
    if any(word in lowered for word in LIGHT_WORDS):
        return color
    return None   # e.g. "Белка" alone: a lore word, not a light order
 
 
def handle_light(text):
    """Return a reply string if the message was a light order, otherwise None."""
    command = parse_light(text)
    if command is None:
        return None
    try:
        return R.apply_rgb(R.validate_rgb(command))
    except Exception as error:   # GPIO or sound problems must not break the chat
        return f"Light error: {error}"
 