import json
import re
from unicodedata import combining, normalize


def search_text(value):
    decomposed = normalize("NFKD", value.casefold()).replace("đ", "d")
    plain = "".join(char for char in decomposed if not combining(char))
    return " ".join(re.findall(r"[a-z0-9]+", plain))


BRAND_NAMES = {
    "ChatGPT": r"chat ?gpt|gpt (?:go|plus|pro|business|trial)",
    "Gemini": r"gemini|google (?:ai|ultra|flow)|veo ?[34]|slot ultra(?!.*antigravity)|ultra (?:x20|20x)",
    "Antigravity": r"antigravity",
    "Canva": r"canva",
    "CapCut": r"cap ?cut",
    "Netflix": r"netflix",
    "YouTube": r"you ?tube|ytb(?: pre)?",
    "Codex": r"codex",
    "Claude": r"claude",
    "Google One": r"google one",
    "Adobe": r"adobe",
    "AdGuard": r"adguard",
    "Apple": r"apple (?:id|music)",
    "iCloud": r"i ?cloud",
    "AutoDesk": r"autodesk",
    "AWS": r"aws",
    "Brain.fm": r"brain ?fm",
    "Coursera": r"coursera",
    "Crunchyroll": r"crunchyroll",
    "Cursor": r"cursor",
    "DeepSeek": r"deep ?seek",
    "Discord": r"discord",
    "Dreamina": r"dreamina",
    "Duolingo": r"duolingo|doulingo",
    "ElevenLabs": r"eleven?s? ?labs?|elevenereadr|eleven ?reader",
    "Elser AI": r"elser",
    "ExpressVPN": r"express ?vpn",
    # Sellers list Facebook accounts and Business Managers without naming Facebook.
    "Facebook": r"facebook|fan ?page|bm[0-9]+|clone (?:ngoai|new|reg)|(?:acc|clone) ngoai|(?<!twitter )ngoai co",
    "Figma": r"figma",
    "Flora AI": r"flora ai",
    "FPT Play": r"fpt ?play",
    "Freepik": r"freepik|magnific",
    "Galaxy Play": r"galaxy ?play",
    "Gamma": r"gamma",
    "Genspark": r"genspark",
    "GitHub": r"git ?hub",
    "Gmail": r"gmail",
    "Google Cloud": r"google cloud",
    "GPM Login": r"gpm ?login",
    "Grok": r"grok",
    "HeyGen": r"hey ?gen",
    "Higgsfield": r"higgs?field|higg",
    "HMA VPN": r"hma(?: vpn)?",
    "Hotspot Shield": r"hotspot shield",
    "iQIYI": r"iqiyi",
    "JetBrains": r"jet ?brains?",
    "Kahoot": r"kahoot",
    "Kaspersky": r"kaspersky",
    "Kimi": r"kimi",
    "Kling": r"kling(?: ?ai)?",
    "Krea": r"krea",
    "Leonardo AI": r"leonardo(?: ai)?",
    "LinkedIn": r"linked ?in",
    "Locket": r"locket",
    "Lovable": r"love?able",
    "MB Bank": r"mb ?bank",
    "Meitu": r"meitu",
    "Microsoft 365": r"(?:microsoft )?(?:office|365)|o365|copilot|ms 365",
    "MiniMax": r"mini ?max",
    "Muse AI": r"muse(?: ai)?",
    "Newtake": r"newtake",
    "NordVPN": r"nord ?vpn",
    "Norton VPN": r"norton(?: vpn)?",
    "Notion": r"notion",
    "OpenArt": r"open ?art",
    "Outlook": r"outlook|hotmail",
    "Perplexity": r"perplexity",
    "PIA VPN": r"pia ?vpn",
    "Proton": r"proton(?: ?vpn)?",
    "PureVPN": r"pure ?vpn",
    "Qwen": r"qwen",
    "Runway": r"runway",
    "Scribd": r"scribd",
    "Seedance": r"seedance",
    "Spotify": r"spotify",
    "Studocu": r"studocu",
    "Suno": r"suno",
    "Surfshark": r"surf ?shark",
    "Telegram": r"telegram",
    "TikTok": r"tik ?tok(?:vn)?",
    "TV360": r"tv ?360",
    "VidIQ": r"vid ?iq",
    "VieON": r"vie ?on",
    "Voice AI": r"voice ?ai",
    "VTV Prime": r"vtv prime",
    "WeChat": r"we ?chat",
    "Windows": r"windows",
    "Wink": r"wink",
    "Xingtu": r"xing ?tu",
    "Youku": r"youku",
    "Zoom": r"zoom",
    "Airtable": r"airtable",
    "Bybit": r"bybit",
    "Framer": r"framer",
    "Granola": r"granola",
    "HBO Max": r"hbo(?: max)?",
    "iLovePDF": r"i ?love ?pdf",
    "Instagram": r"i?nstagram",
    "IPVanish": r"ip ?vanish",
    "Jam": r"jam (?:team|pro)",
    "Linear": r"linear",
    "Mobbin": r"mobbin",
    "n8n": r"n8n",
    "OnlyFans": r"only ?fans?",
    "PayPal": r"pay ?pal",
    "Prime Video": r"prime (?:video|vedio)",
    "Railway": r"rail?way",
    "Replit": r"replit",
    "Steam": r"steam",
    "Udemy": r"udemy",
    "Unity": r"unity",
}

BRANDS = {search_text(label).replace(" ", "_"): label for label in BRAND_NAMES}
BRAND_PATTERN = re.compile("|".join(fr"(?P<{key}>\b(?:{BRAND_NAMES[label]})\b)" for key, label in BRANDS.items()))
FEATURED_BRANDS = ("chatgpt", "gemini", "canva", "capcut", "netflix", "youtube")
BRANDS["other"] = "Khác"
BRAND_KEYS = {label: key for key, label in BRANDS.items()}

# Each is an emoji: the bot sends it inside <tg-emoji>, and Telegram refuses a message whose custom emoji wraps other text.
BRAND_MARKERS = {
    "chatgpt": "✳️", "gemini": "✨", "antigravity": "🌈", "canva": "🎨", "capcut": "✂️", "netflix": "🎬", "youtube": "▶️",
    "adguard": "🛡️", "adobe": "🔺", "apple": "🍎", "icloud": "☁️", "autodesk": "📐", "aws": "☁️", "brain_fm": "🎧",
    "claude": "☀️", "codex": "⌨️", "coursera": "🎓", "crunchyroll": "🍥", "cursor": "🖱️", "deepseek": "🐋",
    "discord": "🎮", "dreamina": "💫", "duolingo": "🦉", "elevenlabs": "🎙️", "elser_ai": "🎞️", "expressvpn": "🛡️",
    "facebook": "🔵", "figma": "🖍️", "flora_ai": "🌿", "fpt_play": "🟠", "freepik": "🖼️", "galaxy_play": "🌌",
    "gamma": "📊", "genspark": "⚡", "github": "🐙", "gmail": "✉️", "google_cloud": "🌤️", "google_one": "1️⃣",
    "gpm_login": "🔑", "grok": "🤖", "heygen": "🗣️", "higgsfield": "🎥", "hma_vpn": "🛡️", "hotspot_shield": "🛡️",
    "iqiyi": "🟢", "jetbrains": "💻", "kahoot": "❓", "kaspersky": "🛡️", "kimi": "🌙", "kling": "🎞️", "krea": "🖌️",
    "leonardo_ai": "🖼️", "linkedin": "💼", "locket": "💛", "lovable": "💜", "mb_bank": "🏦", "meitu": "🌸",
    "microsoft_365": "🪟", "minimax": "🌀", "muse_ai": "🎛️", "newtake": "🎬", "nordvpn": "🏔️", "norton_vpn": "✅",
    "notion": "📝", "openart": "🎨", "outlook": "📧", "perplexity": "🔍", "pia_vpn": "🔒", "proton": "🟣",
    "purevpn": "🛡️", "qwen": "💠", "runway": "🎞️", "scribd": "📖", "seedance": "🎥", "spotify": "🎧", "studocu": "📚",
    "suno": "🎵", "surfshark": "🌊", "telegram": "✈️", "tiktok": "🎵", "tv360": "📺", "vidiq": "📈", "vieon": "📺",
    "voice_ai": "🔊", "vtv_prime": "📺", "wechat": "💬", "windows": "🪟", "wink": "😉", "xingtu": "✨",
    "youku": "▶️", "zoom": "📹", "other": "📦",
    "airtable": "🗂️", "bybit": "🪙", "framer": "🔷", "granola": "🥣", "hbo_max": "🎦", "ilovepdf": "📄",
    "instagram": "📸", "ipvanish": "🛡️", "jam": "🍓", "linear": "📏", "mobbin": "📱", "n8n": "🔗",
    "onlyfans": "🔵", "paypal": "💳", "prime_video": "🎬", "railway": "🚆", "replit": "🧩", "steam": "🎮",
    "udemy": "🎓", "unity": "🎲",
}


def product_brand(name):
    match = BRAND_PATTERN.search(search_text(name))
    return match.lastgroup if match else "other"


# The featured list only affects ordering and short button labels. Product details,
# IDs, stock, prices and purchase rules always come from the current catalog.
_GEMINI_FEATURED = (
    ("Gemini API 50$ 1 tháng BHF", "🔥 Gemini API 50$ 1 tháng BHF"),
    ("Gemini API 30$ 1 tháng BHF", "🔥 Gemini API 30$ 1 tháng BHF"),
    ("CDK Slot Gemini Pro 5TB chính chủ 1 năm BHF", "CDK Pro 5TB chính chủ 1 năm BHF"),
    ("Slot Gemini Pro (Có model bậc cao) 3 tháng BHF", "💗 Pro bậc cao 3 tháng BHF"),
    ("Slot Gemini Pro (Có model bậc cao) 6 tháng BHF", "💗 Pro bậc cao 6 tháng BHF"),
    ("Slot Gemini Pro+ 5TB Drive 12 tháng BH 24H", "💗 Pro+ 5TB Drive 12 tháng BH 24H"),
    ("Slot Gemini Pro (Có model bậc cao) 1 tháng BHF", "💗 Pro bậc cao 1 tháng BHF"),
    ("Slot add family Gemini Pro Full model 3 tháng BH 24H", "💗 Pro Family Full 3 tháng BH 24H"),
    ("Google One 100GB 1 slot A 1 năm BHF", "Google One 100GB 1 slot A 1 năm BHF"),
)
_GEMINI_BUTTONS = {search_text(name): (rank, label) for rank, (name, label) in enumerate(_GEMINI_FEATURED)}


def gemini_button(name):
    # The supplier also spells "Full model" as "Fulll model".
    key = search_text(name).replace("fulll model", "full model")
    return _GEMINI_BUTTONS.get(key, (len(_GEMINI_BUTTONS), None))


def listing_brands(name):
    brand = product_brand(name)
    if brand == "google_one" and gemini_button(name)[1]:
        return brand, "gemini"
    return (brand,)


def listing_label(name, *, gemini=False):
    short = gemini_button(name)[1] if gemini else None
    return short or (name if len(name) <= 31 else name[:30].rstrip() + "…")


# A folder the shop made in the web admin; brand folders use their brand key.
CUSTOM_FOLDER = re.compile(r"f[1-9][0-9]{0,3}")
MAX_FOLDER_ROW = 4


def saved(settings, key, kind):
    """A JSON setting of the given kind, or an empty one."""
    try:
        value = json.loads(settings.get(key) or "null")
    except ValueError:
        value = None
    return value if isinstance(value, kind) else kind()


def folder_design(settings):
    """The catalog menu the shop designed in the web admin, from its settings.

    Returns (rows, names, assign): rows of folder keys as the menu shows them (empty when not designed), the shop's
    folder names (a custom folder exists only while it has one) and product id -> the folder it was moved to.
    """
    def load(key, kind):
        return saved(settings, key, kind)

    names = {key: name.strip()[:40] for key, name in load("folder_names", dict).items()
             if (key in BRANDS or CUSTOM_FOLDER.fullmatch(key)) and isinstance(name, str) and name.strip()}
    known = lambda key: isinstance(key, str) and (key in BRANDS or key in names)
    rows = [[key for key in row if known(key)][:MAX_FOLDER_ROW] for row in load("folder_rows", list) if isinstance(row, list)]
    assign = {product: key for product, key in load("folder_assign", dict).items() if isinstance(product, str) and known(key)}
    return [row for row in rows if row], names, assign


def folder_look(settings):
    """(icons, order): the brand whose animated icon a folder shows instead of its own, and the order the shop gave the
    products inside a folder (product ids; the rest follow in the usual order)."""
    folder = lambda key: isinstance(key, str) and (key in BRANDS or CUSTOM_FOLDER.fullmatch(key))
    icons = {key: brand for key, brand in saved(settings, "folder_icons", dict).items() if folder(key) and brand in BRANDS}
    order = {key: [item for item in items if isinstance(item, str)][:500] for key, items in saved(settings, "folder_order", dict).items()
             if folder(key) and isinstance(items, list)}
    return icons, order


def brand_sort_key(brand):
    if brand in FEATURED_BRANDS:
        return 0, FEATURED_BRANDS.index(brand)
    if brand == "other":
        return 2, ""
    return 1, BRANDS[brand].casefold()
