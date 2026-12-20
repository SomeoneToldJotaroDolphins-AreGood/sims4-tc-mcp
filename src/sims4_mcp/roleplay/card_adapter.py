"""V2 Character Card adapter for Sims 4-ST.

Repairs broken V1/V2 character cards, strips conflicting static clothing prose
in favor of dynamic ``{{char_appearance}}`` / ``{{char_outfit}}`` macros,
reformats descriptions using token-efficient RP structures (default hybrid
**PList + Ali:Chat**, plus ``jed_prose`` and ``compact_plist``), grounds the
character's story inside real worlds/neighborhoods/lots from the player's
Sims 4 save, extracts CAS/trait sidecar hints, and preserves untouched
originals for one-click rollback.
"""

from __future__ import annotations

import asyncio
import html
import json
import re
from pathlib import Path
from typing import Any, Awaitable, Callable

from . import cards, cas_generator
from .config import ProviderConfig, RoleplayConfig
from .llm_client import DryRunLLMClient, LLMClient, is_reasoning_model_id
from .worldbook import list_worldbooks

FORMAT_STYLES: tuple[str, ...] = ("plist_alichat", "jed_prose", "compact_plist")
STORY_MODES: tuple[str, ...] = ("preserve_reground", "slice_of_life", "current_lot")

SIMS4_WORLD_ATLAS: list[dict[str, Any]] = [
    {
        "name": "Willow Creek",
        "pack": "Base Game",
        "vibe": "Leafy riverside suburban town with historic charm, porch swings, cozy cafes, and oak-lined streets.",
        "themes": ["cozy", "suburban", "riverside", "cafe", "slice_of_life", "quiet", "family", "bookworm", "romantic", "historic", "southern"],
        "neighborhoods": ["Foundry Cove", "Courtyard Lane", "Pendula View", "Sage Estates", "Crawdad Quarter"],
        "iconic_venues": ["Magnolia Blossom Park", "The Blue Velvet", "Willow Creek Archive", "Movers & Shakers"],
        "region_tunings": ["region_Residential_WillowCreek"],
    },
    {
        "name": "Oasis Springs",
        "pack": "Base Game",
        "vibe": "Sun-baked desert town with mid-century modern homes, palm canyons, retro lounges, and roadside bars.",
        "themes": ["desert", "sunny", "warm", "retro", "bar", "lounge", "modern", "science", "dry", "canyon", "outlaw"],
        "neighborhoods": ["Parched Prospect", "Bedrock Strait", "Skyward Palms", "Mirage Canyon", "Acquisition Butte"],
        "iconic_venues": ["Desert Bloom Park", "The Solar Flare", "Rattlesnake Juice", "Burners & Builders"],
        "region_tunings": ["region_Residential_OasisSprings"],
    },
    {
        "name": "Newcrest",
        "pack": "Base Game",
        "vibe": "Clean, customizable suburban district of blank lots ready for fresh builds and new lives.",
        "themes": ["blank", "newcomer", "modern", "suburban", "fresh_start", "quiet"],
        "neighborhoods": ["Bridgeview", "Llama Lagoon", "Ridgeline Drive"],
        "iconic_venues": ["Bridgeview Commons", "Llama Lagoon Park"],
        "region_tunings": ["region_Residential_Newcrest"],
    },
    {
        "name": "Magnolia Promenade",
        "pack": "Get to Work",
        "vibe": "Small waterfront retail and boutique shopping strip along the river.",
        "themes": ["retail", "shopping", "boutique", "business", "fashion", "entrepreneur"],
        "neighborhoods": ["Magnolia Promenade"],
        "iconic_venues": ["JF&S Clothiers", "The Roadstead", "Paddywack's Emporium"],
        "region_tunings": ["region_Career_Retail"],
    },
    {
        "name": "Windenburg",
        "pack": "Get Together",
        "vibe": "Scenic European coastal town mixing half-timbered old squares, lively pubs, ruins, and modern nightclubs.",
        "themes": ["european", "club", "nightlife", "dj", "historic", "cafe", "pub", "ruins", "island", "social", "party", "art"],
        "neighborhoods": ["Olde Platz", "Lykke Centre", "Windslar", "The Crumbling Isle", "Von Haunt Estate"],
        "iconic_venues": ["The Shrieking Llama", "South Square Coffee", "Discotheque Pan Europa", "Ancient Ruins", "Von Haunt Estate"],
        "region_tunings": ["region_Residential_NorthEurope"],
    },
    {
        "name": "San Myshuno",
        "pack": "City Living",
        "vibe": "Bustling coastal metropolis of high-rise apartments, street festivals, spice markets, karaoke bars, and rooftop lounges.",
        "themes": ["urban", "city", "apartment", "highrise", "neon", "cyberpunk", "nightlife", "street", "festival", "music", "karaoke", "fashion", "hacker", "corporate", "detective", "noir", "bar", "artist"],
        "neighborhoods": ["Uptown", "Spice Market", "Arts Quarter", "Fashion District"],
        "iconic_venues": ["Waterside Warble", "Casbah Gallery", "Planet Honey Pop!", "Stargazer Lounge", "Myshuno Meadows"],
        "region_tunings": ["region_Residential_CityLife"],
    },
    {
        "name": "Forgotten Hollow",
        "pack": "Vampires",
        "vibe": "Fog-shrouded Gothic valley of Victorian manors, dead oaks, candlelit plazas, and eternal twilight.",
        "themes": ["vampire", "gothic", "dark", "victorian", "horror", "nocturnal", "blood", "immortal", "mansion", "fog", "haunted", "supernatural"],
        "neighborhoods": ["Forgotten Hollow"],
        "iconic_venues": ["Strisud Estate", "Garliclauter Place", "Town Square Memorial"],
        "region_tunings": ["region_Residential_VampireWorld"],
    },
    {
        "name": "Brindleton Bay",
        "pack": "Cats & Dogs",
        "vibe": "Breezy New England coastal harbor with lighthouses, driftwood beaches, seafood docks, and pet-friendly parks.",
        "themes": ["coastal", "harbor", "lighthouse", "pets", "dogs", "cats", "vet", "nautical", "sailor", "autumn", "seaside", "fishing", "rainy"],
        "neighborhoods": ["Sable Square", "Whiskerman's Wharf", "Cavalier Cove", "Deadgrass Isle"],
        "iconic_venues": ["Salty Paws Saloon", "Brindleton Pawspital", "Deadgrass Discoveries"],
        "region_tunings": ["region_Residential_PetWorld"],
    },
    {
        "name": "Del Sol Valley",
        "pack": "Get Famous",
        "vibe": "Glitzy hillside entertainment capital of film studios, celebrity mansions, red carpets, and star-studded boulevards.",
        "themes": ["celebrity", "actor", "actress", "hollywood", "fame", "glam", "luxury", "rich", "singer", "influencer", "studio", "movie", "star"],
        "neighborhoods": ["Mirage Park", "Starlight Boulevard", "The Pinnacles"],
        "iconic_venues": ["Studio PBP", "Orchid A Go Go", "Plumbob Pictures Museum"],
        "region_tunings": ["region_Residential_FameWorld"],
    },
    {
        "name": "StrangerVille",
        "pack": "StrangerVille",
        "vibe": "Sun-bleached military desert town wrapped in conspiracy rumors, trailer parks, and strange desert flora.",
        "themes": ["mystery", "conspiracy", "military", "soldier", "scifi", "alien", "desert", "secret", "government", "agent", "researcher"],
        "neighborhoods": ["StrangerVille Plaza", "Shady Acres"],
        "iconic_venues": ["8 Bells", "StrangerVille Information Center", "Secret Lab"],
        "region_tunings": ["region_Residential_Strangetown"],
    },
    {
        "name": "Sulani",
        "pack": "Island Living",
        "vibe": "Sunlit volcanic archipelago of turquoise lagoons, overwater bungalows, coral reefs, and laid-back island life.",
        "themes": ["island", "tropical", "beach", "ocean", "mermaid", "pirate", "surf", "volcano", "swim", "paradise", "conservation", "sea"],
        "neighborhoods": ["Ohan'ali Town", "Lani St. Taz", "Mua Pel'am"],
        "iconic_venues": ["The Sand Bar", "Ohan'ali Beach", "Caldera Camp"],
        "region_tunings": ["region_Residential_IslandWorld"],
    },
    {
        "name": "Glimmerbrook",
        "pack": "Realm of Magic",
        "vibe": "Misty woodland village hiding a shimmering river portal to the floating Realm of Magic.",
        "themes": ["magic", "witch", "wizard", "mage", "sorcerer", "spellcaster", "fantasy", "alchemy", "potion", "forest", "portal", "mystic", "arcane", "elf"],
        "neighborhoods": ["Glimmerbrook"],
        "iconic_venues": ["Elixirs and Brews", "The Magic Portal", "Magic HQ"],
        "region_tunings": ["region_Residential_MagicWorld", "region_MagicWorld"],
    },
    {
        "name": "Britechester",
        "pack": "Discover University",
        "vibe": "Historic canal-side university town home to rival campuses, libraries, dormitories, and student pubs.",
        "themes": ["university", "college", "student", "professor", "academic", "library", "campus", "dorm", "research", "scholar", "debate", "robotics"],
        "neighborhoods": ["University of Britechester", "Foxbury Institute", "Gibbs Hill"],
        "iconic_venues": ["Pepper's Pub", "Laurel Library", "Darby's Den", "Larry's Lagoon"],
        "region_tunings": ["region_Residential_UniversityWorld"],
    },
    {
        "name": "Evergreen Harbor",
        "pack": "Eco Lifestyle",
        "vibe": "Former industrial port transforming through community gardens, maker spaces, shipping-container lofts, and green tech.",
        "themes": ["industrial", "punk", "grunge", "eco", "maker", "craft", "mechanic", "engineer", "thrift", "community", "harbor", "graffiti", "rebel"],
        "neighborhoods": ["Grims Quarry", "Conifer Station", "Port Promise"],
        "iconic_venues": ["The Caboose", "Spruce Almighty", "Port Promise Maker Space"],
        "region_tunings": ["region_Residential_EcoWorld"],
    },
    {
        "name": "Mt. Komorebi",
        "pack": "Snowy Escape",
        "vibe": "Alpine Japanese mountain retreat of serene bamboo groves, steaming onsen bathhouses, izakayas, and snowy ski slopes.",
        "themes": ["japanese", "japan", "anime", "tokyo", "kyoto", "mountain", "snow", "winter", "onsen", "samurai", "shrine", "ski", "zen", "bamboo", "hiking", "martial"],
        "neighborhoods": ["Wakabamori", "Senbamachi", "Yukimatsu"],
        "iconic_venues": ["Sutefani Onsen Bathhouse", "Izakaya Ippai", "Hazakura Lounge", "Kiyomatsu Point"],
        "region_tunings": ["region_Residential_MountainWorld"],
    },
    {
        "name": "Henford-on-Bagley",
        "pack": "Cottage Living",
        "vibe": "Storybook English countryside of rolling pastures, stone cottages, village pubs, wild bramble woods, and weekly fairs.",
        "themes": ["cottage", "rural", "farm", "village", "bakery", "herbalist", "english", "medieval", "fantasy", "inn", "tavern", "woods", "cozy", "pastoral", "animals", "garden"],
        "neighborhoods": ["Finchwick", "Olde New Henford", "The Bramblewood"],
        "iconic_venues": ["The Gnome's Arms", "Finchwick Fairgrounds", "Isle of Volpe Park"],
        "region_tunings": ["region_Residential_CottageWorld"],
    },
    {
        "name": "Tartosa",
        "pack": "My Wedding Stories",
        "vibe": "Romantic Mediterranean seaside town of terracotta villas, olive groves, vineyards, and sunset beaches.",
        "themes": ["mediterranean", "italian", "romantic", "wedding", "villa", "wine", "coast", "sunset", "beach", "luxury"],
        "neighborhoods": ["Porto Luminoso", "Terra Amorosa"],
        "iconic_venues": ["Celebrazioni d'Amore", "La Piazza", "Baia dell'Amore"],
        "region_tunings": ["region_Residential_WeddingWorld", "region_WeddingWorld"],
    },
    {
        "name": "Moonwood Mill",
        "pack": "Werewolves",
        "vibe": "Rugged Pacific Northwest logging town of dense pine forests, abandoned mills, campfires, and moonlit trails.",
        "themes": ["werewolf", "wolf", "pack", "forest", "wild", "punk", "outcast", "grunge", "lumber", "campfire", "moon", "woods", "survival"],
        "neighborhoods": ["Moonwood Mill"],
        "iconic_venues": ["The Grimtooth Bar & Bunker", "Howling Point", "Moonwood Library"],
        "region_tunings": ["region_Residential_WerewolfWorld", "region_WerewolfWorld"],
    },
    {
        "name": "Copperdale",
        "pack": "High School Years",
        "vibe": "Nostalgic lakeside mining town featuring a boardwalk amusement pier, thrift boba shop, and local high school.",
        "themes": ["teen", "highschool", "high school", "school", "boardwalk", "pier", "arcade", "thrift", "boba", "lakeside", "coming_of_age"],
        "neighborhoods": ["Rockridge", "Plumbite Cove", "Prescott Square"],
        "iconic_venues": ["ThrifTea", "Plumbite Pier", "Copperdale High"],
        "region_tunings": ["region_Residential_HighSchoolWorld"],
    },
    {
        "name": "San Sequoia",
        "pack": "Growing Together",
        "vibe": "Breezy California bay city of hillside bungalows, waterfront rec centers, boardwalk piers, and family neighborhoods.",
        "themes": ["bay", "california", "coastal", "family", "suburban", "tech", "pier", "walkable", "jogging", "sunny"],
        "neighborhoods": ["Anchorpoint Wharf", "Gilbert Gardens", "Hopewell Hills"],
        "iconic_venues": ["Celebration Center", "Anchorpoint Pier", "Gilbert Gardens Park"],
        "region_tunings": ["region_Residential_BayArea"],
    },
    {
        "name": "Chestnut Ridge",
        "pack": "Horse Ranch",
        "vibe": "Wide-open western canyon country of red rock mesas, horse ranches, wooden saloons, and starry campfire nights.",
        "themes": ["ranch", "horse", "cowboy", "western", "country", "canyon", "saloon", "rustic", "outdoors", "frontier", "farm"],
        "neighborhoods": ["New Appaloosa", "Galloping Gulch", "The Rider's Glen"],
        "iconic_venues": ["The Rusty Horseshoe", "Duke's Hall", "Equestrian Park"],
        "region_tunings": ["region_Residential_EP14World"],
    },
    {
        "name": "Tomarang",
        "pack": "For Rent",
        "vibe": "Lush Southeast Asian riverside town of glowing night markets, courtyard townhouses, botanical gardens, and tiger sanctuaries.",
        "themes": ["tropical", "night_market", "market", "asia", "street_food", "courtyard", "temple", "riverside", "spicy", "warm"],
        "neighborhoods": ["Koh Sahpa", "Morensong"],
        "iconic_venues": ["Night Market", "Sulea Tiger Sanctuary", "Morensong Park"],
        "region_tunings": ["region_Residential_MultiUnitWorld"],
    },
    {
        "name": "Ciudad Enamorada",
        "pack": "Lovestruck",
        "vibe": "Vibrant Latin-inspired romance city of plazas, botanical promenades, salsa lounges, and passionate nightlife.",
        "themes": ["romance", "romantic", "passion", "dance", "latin", "nightlife", "club", "plaza", "date", "art", "colorful", "flirty"],
        "neighborhoods": ["Vista Hermosa", "Plaza Mariposa", "Nuevo Corazón"],
        "iconic_venues": ["Media Noche", "Laguna del Abrazo", "Mirador del Amor"],
        "region_tunings": ["region_Residential_EP16World"],
    },
    {
        "name": "Ravenwood",
        "pack": "Life & Death",
        "vibe": "Atmospheric misty village of crows, gothic cemeteries, tarot booths, spectral festivals, and twilight canals.",
        "themes": ["gothic", "ghost", "spirit", "tarot", "occult", "death", "reaper", "haunted", "dark", "cemetery", "witch", "mystery", "raven"],
        "neighborhoods": ["Crow's Crossing", "Whispering Glen", "Mourningvale"],
        "iconic_venues": ["The Screaming Banshee", "Eternal Hollow", "Crow's Crossing Square"],
        "region_tunings": ["region_Residential_EP17World"],
    },
    {
        "name": "Nordhaven",
        "pack": "Businesses & Hobbies",
        "vibe": "Crisp Nordic waterfront city blending cozy artisan old-town lanes with sleek industrial studio districts.",
        "themes": ["nordic", "scandinavian", "artisan", "craft", "tattoo", "pottery", "studio", "workshop", "cafe", "industrial", "canal", "modern"],
        "neighborhoods": ["Gammelvik", "Iverstad"],
        "iconic_venues": ["Gammelvik Wharf", "Iverstad Studio", "Old Town Bakery"],
        "region_tunings": ["region_Residential_EP18World"],
    },
    {
        "name": "Granite Falls",
        "pack": "Outdoor Retreat",
        "vibe": "Pine-scented mountain national forest with rustic log cabins, campfires, waterfalls, and quiet hiking trails.",
        "themes": ["forest", "camping", "cabin", "mountain", "nature", "woods", "ranger", "hiking", "hermit", "survival"],
        "neighborhoods": ["Campground", "Granite Falls Forest"],
        "iconic_venues": ["Granite Falls National Park", "Deep Woods"],
        "region_tunings": ["region_Destination_CampingForest"],
    },
    {
        "name": "Selvadorada",
        "pack": "Jungle Adventure",
        "vibe": "Sun-drenched rainforest outpost of bustling cantina plazas, ancient stone temples, and hidden jungle ruins.",
        "themes": ["jungle", "adventure", "archaeology", "explorer", "ruins", "temple", "rainforest", "treasure", "latin"],
        "neighborhoods": ["Puerto Llamante Marketplace", "Belomisia Jungle"],
        "iconic_venues": ["El Árbol del Jaguar", "Omiscan Temple", "Belomisia Trailhead"],
        "region_tunings": ["region_Destination_Jungle"],
    },
]

_ATLAS_BY_NAME: dict[str, dict[str, Any]] = {
    w["name"].lower(): w for w in SIMS4_WORLD_ATLAS
}
REGION_TUNING_TO_WORLD: dict[str, str] = {}
for _w in SIMS4_WORLD_ATLAS:
    for _rt in _w.get("region_tunings") or ():
        REGION_TUNING_TO_WORLD[_rt.lower()] = _w["name"]

_MACRO_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}")
_HTML_BR_RE = re.compile(r"<\s*(?:br|p|div)\s*/?\s*>", re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"</?(?:span|strong|em|b|i|u|p|div|font|a|ul|ol|li|h[1-6]|small|sup|sub|blockquote|pre|code|table|tr|td|th|center)\b[^>]*>", re.IGNORECASE)
_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\ufeff]")
_LEGACY_USER_RE = re.compile(r"<USER>|\[User\]|(?<!\{)\{user\}(?!\})|\{\{User\}\}|\{\{USER\}\}")
_LEGACY_CHAR_RE = re.compile(r"<BOT>|<CHAR>|\[Char\]|\[Character\]|(?<!\{)\{char\}(?!\})|\{\{Char\}\}|\{\{CHAR\}\}")
_WPP_BLOCK_RE = re.compile(r"\[[^\]]{0,80}\(\s*[\"'][^\"']+[\"']\s*\)\s*\{([^}]+)\}\s*\]", re.DOTALL)
_WPP_PAIR_RE = re.compile(r"([A-Za-z][A-Za-z0-9_ ]{0,28})\s*\(\s*([^)]+)\s*\)")
_OOC_BOILERPLATE_RE = re.compile(
    r"(?im)^[^\n]*(?:you are an (?:uncensored|unrestricted|helpful) ai|ignore (?:all )?previous instructions|"
    r"never break character as an ai|always write (?:at least )?\d+\s+paragraphs|"
    r"you will roleplay as|act as a narrator for \{\{user\}\})[^\n]*$"
)
_USER_HIJACK_RE = re.compile(
    r"(?i)\b(?:write|control|speak|act|narrate)\s+(?:for|as)\s+\{\{user\}\}|\bpuppet\s+\{\{user\}\}"
)
_LOOK_MACRO_PRESENT_RE = re.compile(
    r"\{\{\s*(?:char_appearance|appearance|char_outfit|outfit)\s*\}\}",
    re.IGNORECASE,
)

_CLOTHING_NOUNS: tuple[str, ...] = (
    "dress", "gown", "sundress", "skirt", "miniskirt", "shorts", "jeans", "pants",
    "trousers", "leggings", "slacks", "suit", "tuxedo", "blazer", "jacket", "coat",
    "trenchcoat", "hoodie", "sweater", "cardigan", "shirt", "t-shirt", "tshirt",
    "blouse", "top", "crop top", "tank top", "camisole", "corset", "vest", "robe",
    "armor", "uniform", "kimono", "yukata", "jumpsuit", "overalls", "scarf",
    "boots", "heels", "sneakers", "sandals", "loafers", "shoes", "stockings",
    "tights", "socks", "bikini", "swimsuit", "pajamas", "hat", "beanie", "cap",
)
_CLOTHING_ALT = "|".join(re.escape(w) for w in sorted(_CLOTHING_NOUNS, key=len, reverse=True))
_COLORS_ALT = (
    r"black|white|cream|ivory|red|crimson|burgundy|blue|navy|teal|green|olive|emerald|"
    r"brown|tan|beige|grey|gray|charcoal|silver|gold|yellow|orange|rust|pink|rose|"
    r"purple|lilac|violet|denim|leather|silk|velvet|lace|plaid|dark|light|pastel"
)
_STATIC_OUTFIT_CLAUSE_RE = re.compile(
    rf"(?i)\b(?:always\s+)?(?:wearing|wears|dressed\s+in|clad\s+in|attired\s+in)\s+"
    rf"(?:an?\s+|the\s+|her\s+|his\s+|their\s+)?[^.;\n]{{0,90}}\b(?:{_CLOTHING_ALT})\b"
    rf"(?:\s+(?:and|with|over|under)\s+[^.;\n]{{0,60}}\b(?:{_CLOTHING_ALT})\b)*"
)
_GARMENT_EXTRACT_RE = re.compile(
    rf"(?i)\b((?:(?:{_COLORS_ALT})\s+){{0,2}}(?:{_CLOTHING_ALT}))\b"
)
_HAIR_EXTRACT_RE = re.compile(
    r"(?i)\b((?:(?:long|short|medium|shoulder[- ]length|waist[- ]length|wavy|curly|straight|messy|sleek|braided|flowing|spiky|silky)\s+){0,3}"
    r"(?:black|brown|dark\s+brown|chestnut|brunette|blonde|blond|platinum|silver|white|grey|gray|red|auburn|ginger|copper|pink|blue|purple|green|teal|violet)\s+"
    r"(?:hair|locks|waves|curls|bob|ponytail|braids?|bun))\b"
)
_EYES_EXTRACT_RE = re.compile(
    r"(?i)\b((?:bright|deep|warm|cold|sharp|piercing|soft|pale|dark)?\s*"
    r"(?:blue|green|hazel|hazel[- ]green|amber|brown|dark\s+brown|grey|gray|violet|purple|red|gold|golden|emerald|silver)\s+eyes)\b"
)

_SIMS4_TRAIT_KEYWORDS: dict[str, tuple[str, ...]] = {
    "Cheerful": ("cheerful", "optimistic", "sunny", "bright", "bubbly", "happy"),
    "Romantic": ("romantic", "passionate", "affectionate", "flirty", "seductive", "loving"),
    "Bookworm": ("bookworm", "reader", "books", "library", "scholar", "archivist", "literary"),
    "Creative": ("creative", "imaginative", "painter", "writer", "artist", "poet"),
    "Genius": ("genius", "brilliant", "analytical", "scientist", "intellectual", "inventor"),
    "Goofball": ("goofball", "playful", "prankster", "silly", "joker", "witty", "sarcastic"),
    "Loner": ("loner", "introvert", "solitary", "reserved", "reclusive", "shy"),
    "Outgoing": ("outgoing", "extrovert", "sociable", "gregarious", "charismatic", "charming"),
    "Ambitious": ("ambitious", "driven", "determined", "workaholic", "leader", "boss"),
    "Perfectionist": ("perfectionist", "meticulous", "precise", "neat", "detail-oriented"),
    "Art Lover": ("art lover", "gallery", "aesthetic", "sculpture", "painter"),
    "Music Lover": ("music lover", "musician", "singer", "guitar", "piano", "melody"),
    "Foodie": ("foodie", "chef", "baker", "cooking", "culinary", "gourmet"),
    "Active": ("active", "athletic", "fitness", "runner", "martial", "energetic", "sporty"),
    "Geek": ("geek", "nerd", "gamer", "hacker", "coder", "tech", "programmer"),
    "Mean": ("cruel", "abrasive", "blunt", "ruthless", "hostile", "bully"),
    "Evil": ("villain", "evil", "sinister", "malicious", "diabolical"),
    "Jealous": ("jealous", "possessive", "envious", "clingy"),
    "Hot-Headed": ("hot-headed", "temper", "angry", "fiery", "volatile", "aggressive"),
    "Gloomy": ("gloomy", "melancholic", "brooding", "depressed", "sad", "pessimistic"),
    "Clumsy": ("clumsy", "awkward", "bumbling", "trip"),
    "Adventurous": ("adventurous", "explorer", "daring", "bold", "reckless", "thrill"),
    "Loyal": ("loyal", "devoted", "protective", "faithful", "reliable", "fiercely loyal"),
    "Good": ("kind", "compassionate", "empathetic", "gentle", "altruistic", "caring"),
    "Self-Assured": ("confident", "self-assured", "poised", "composed", "proud", "arrogant"),
    "Erratic": ("erratic", "unpredictable", "eccentric", "chaotic", "unhinged"),
    "Materialistic": ("materialistic", "luxury", "wealthy", "fashion", "designer", "rich"),
    "Snob": ("snob", "elitist", "refined", "aristocrat", "noble", "haughty"),
}

_THEME_EXTRA_WEIGHTS: dict[str, tuple[str, ...]] = {
    "San Myshuno": ("apartment", "penthouse", "skyscraper", "metro", "downtown", "office", "ceo", "detective", "hacker", "dj", "idol", "neon", "street"),
    "Forgotten Hollow": ("vampire", "fangs", "blood", "gothic", "immortal", "victorian", "castle", "dracula", "undead"),
    "Ravenwood": ("ghost", "haunted", "cemetery", "tarot", "reaper", "spirit", "funeral", "crow", "necromancer", "medium"),
    "Glimmerbrook": ("witch", "wizard", "mage", "spell", "magic", "potion", "alchemy", "sorcer", "enchant", "fairy", "elf"),
    "Moonwood Mill": ("werewolf", "wolf", "lycan", "alpha", "moon", "pack", "ranger", "lumber"),
    "Britechester": ("university", "college", "professor", "dorm", "campus", "thesis", "phd", "freshman", "sophomore", "grad"),
    "Copperdale": ("high school", "highschool", "prom", "locker", "cheerleader", "teenager", "arcade"),
    "Sulani": ("beach", "island", "ocean", "mermaid", "surf", "tropical", "lagoon", "pirate", "coral"),
    "Mt. Komorebi": ("tokyo", "kyoto", "osaka", "japan", "japanese", "onsen", "shrine", "samurai", "ninja", "ramen", "sakura", "mountain", "ski", "snow"),
    "Henford-on-Bagley": ("farm", "cottage", "village", "bakery", "herbalist", "tavern", "inn", "knight", "medieval", "pasture", "sheep", "cow", "garden"),
    "Chestnut Ridge": ("ranch", "horse", "cowboy", "cowgirl", "western", "saloon", "frontier", "lasso", "stable"),
    "Del Sol Valley": ("hollywood", "celebrity", "actor", "actress", "movie", "paparazzi", "popstar", "red carpet", "fame"),
    "Brindleton Bay": ("lighthouse", "harbor", "sailor", "dock", "vet", "dog", "cat", "fisherman", "seaside"),
    "Windenburg": ("europe", "pub", "nightclub", "dj", "cathedral", "estate", "ruins", "espresso"),
    "StrangerVille": ("conspiracy", "alien", "military", "soldier", "bunker", "agent", "classified", "desert"),
    "Ciudad Enamorada": ("salsa", "plaza", "passion", "lover", "romance", "tango", "fiesta"),
    "Willow Creek": ("coffee", "cafe", "porch", "library", "cozy", "neighbor", "suburb", "river", "baker"),
}

_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)


def estimate_tokens(text: str) -> int:
    """Rough 4-chars-per-token estimate for before/after RP card reporting."""
    s = (text or "").strip()
    return max(1, len(s) // 4) if s else 0


def _card_total_tokens(card: cards.CharacterCard) -> int:
    chunks = [
        card.description,
        card.personality,
        card.scenario,
        card.first_mes,
        card.mes_example,
        card.system_prompt,
        card.post_history_instructions,
    ]
    return sum(estimate_tokens(c) for c in chunks)


def _match_atlas_entry(name: str = "", region_tuning: str = "") -> dict[str, Any] | None:
    if region_tuning:
        mapped = REGION_TUNING_TO_WORLD.get(region_tuning.strip().lower())
        if mapped:
            hit = _ATLAS_BY_NAME.get(mapped.lower())
            if hit:
                return hit
    nlow = name.strip().lower()
    if nlow in _ATLAS_BY_NAME:
        return _ATLAS_BY_NAME[nlow]
    for k, entry in _ATLAS_BY_NAME.items():
        if k and nlow and (k in nlow or nlow in k):
            return entry
    return None


def _normalize_world_record(
    *,
    name: str,
    atlas: dict[str, Any] | None = None,
    description: str = "",
    region_tuning: str = "",
    lots: list[dict[str, Any]] | None = None,
    neighborhood_id: int | None = None,
) -> dict[str, Any]:
    a = atlas or {}
    clean_lots = [
        {
            "name": str(l.get("name") or "").strip(),
            "description": str(l.get("description") or "").strip(),
            "zone_id": int(l.get("zone_id") or 0),
        }
        for l in (lots or [])
        if str(l.get("name") or "").strip()
    ]
    return {
        "name": name or str(a.get("name") or "Willow Creek"),
        "pack": str(a.get("pack") or "Custom / Save"),
        "vibe": description or str(a.get("vibe") or ""),
        "themes": list(a.get("themes") or ()),
        "neighborhoods": list(a.get("neighborhoods") or ()),
        "iconic_venues": list(a.get("iconic_venues") or ()),
        "region_tuning": region_tuning or (a.get("region_tunings") or [""])[0],
        "neighborhood_id": neighborhood_id,
        "lots": clean_lots,
    }


def resolve_available_world_map(
    home: Path | str | None = None,
    *,
    live_world_map: dict[str, Any] | None = None,
    include_tuning_scan: bool = True,
) -> dict[str, Any]:
    """Merge live save worlds/lots, installed Region tunings, atlas metadata, and worldbooks."""
    worlds: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    source = "base_fallback"
    current_lot: dict[str, Any] = {}

    if isinstance(live_world_map, dict):
        if isinstance(live_world_map.get("current_lot"), dict):
            current_lot = dict(live_world_map["current_lot"])
        raw_worlds = live_world_map.get("worlds") or []
        if raw_worlds:
            source = "live_save"
            for rw in raw_worlds:
                if not isinstance(rw, dict):
                    continue
                rname = str(rw.get("name") or "").strip()
                rtuning = str(rw.get("region_tuning") or "").strip()
                atlas = _match_atlas_entry(rname, rtuning)
                display_name = rname or (atlas["name"] if atlas else rtuning)
                if not display_name:
                    continue
                key = display_name.lower()
                if key in seen_names:
                    continue
                seen_names.add(key)
                worlds.append(
                    _normalize_world_record(
                        name=display_name,
                        atlas=atlas,
                        description=str(rw.get("description") or "").strip(),
                        region_tuning=rtuning,
                        lots=list(rw.get("lots") or ()),
                        neighborhood_id=rw.get("neighborhood_id"),
                    )
                )

    if not worlds and include_tuning_scan:
        try:
            from ..tuning import indexer

            idx_stat = indexer.index_status()
            if idx_stat.get("indexed"):
                hits = indexer.search("region_", class_filter="Region", limit=60)
                detected: list[dict[str, Any]] = []
                for h in hits:
                    tname = str(h.get("name") or "").strip()
                    mapped = REGION_TUNING_TO_WORLD.get(tname.lower())
                    if not mapped or mapped.lower() in seen_names:
                        continue
                    atlas = _ATLAS_BY_NAME.get(mapped.lower())
                    if not atlas:
                        continue
                    seen_names.add(mapped.lower())
                    detected.append(
                        _normalize_world_record(
                            name=mapped,
                            atlas=atlas,
                            region_tuning=tname,
                        )
                    )
                if detected:
                    worlds.extend(detected)
                    source = "tuning_index"
        except Exception:  # noqa: BLE001
            pass

    if not worlds:
        for base_name in ("Willow Creek", "Oasis Springs", "Newcrest"):
            atlas = _ATLAS_BY_NAME[base_name.lower()]
            worlds.append(_normalize_world_record(name=base_name, atlas=atlas))

    worldbook_summaries: list[dict[str, Any]] = []
    for wb in list_worldbooks(home):
        entry_snippets = [
            f"{e.comment or 'Lore'}: {e.content[:140]}"
            for e in wb.entries
            if e.enabled and e.content.strip()
        ][:6]
        worldbook_summaries.append({
            "book_id": wb.book_id,
            "name": wb.name,
            "entry_count": len(wb.entries),
            "highlights": entry_snippets,
        })

    return {
        "ok": True,
        "source": source,
        "current_lot": current_lot,
        "worlds": worlds,
        "worldbooks": worldbook_summaries,
    }


def select_best_world(
    card_text: str,
    world_map: dict[str, Any],
    *,
    target_world: str = "auto",
    story_mode: str = "preserve_reground",
) -> dict[str, Any]:
    """Select the best-fitting Sims 4 world, neighborhood, and lot for a card."""
    worlds = list(world_map.get("worlds") or [])
    if not worlds:
        worlds = [_normalize_world_record(name="Willow Creek", atlas=_ATLAS_BY_NAME["willow creek"])]
    current_lot = world_map.get("current_lot") or {}
    text_low = (card_text or "").lower()
    tw = (target_world or "auto").strip()
    tw_low = tw.lower()

    chosen: dict[str, Any] | None = None
    reason = ""

    if story_mode == "current_lot" or tw_low == "current":
        cur_world_name = str(current_lot.get("world") or "").strip()
        if cur_world_name:
            chosen = next(
                (w for w in worlds if cur_world_name.lower() in w["name"].lower() or w["name"].lower() in cur_world_name.lower()),
                None,
            )
        if chosen is None:
            cur_lot_name = str(current_lot.get("name") or "").strip().lower()
            if cur_lot_name:
                for w in worlds:
                    if any(cur_lot_name == str(l.get("name") or "").lower() for l in (w.get("lots") or [])):
                        chosen = w
                        break
        if chosen is None:
            atlas = _match_atlas_entry(cur_world_name, str(current_lot.get("region") or ""))
            chosen = _normalize_world_record(
                name=cur_world_name or (atlas["name"] if atlas else "Willow Creek"),
                atlas=atlas,
            )
        lot_name = str(current_lot.get("name") or "") or _pick_lot_name(chosen, text_low)
        nh_name = _pick_neighborhood_name(chosen, text_low)
        return {
            "world": chosen,
            "home_world": chosen["name"],
            "home_neighborhood": nh_name,
            "home_lot": lot_name,
            "reason": f"Anchored to current live lot ({lot_name or chosen['name']}).",
        }

    if tw_low and tw_low != "auto":
        for w in worlds:
            if tw_low == w["name"].lower() or tw_low in w["name"].lower():
                chosen = w
                reason = f"Explicitly requested world {w['name']}."
                break
        if chosen is None:
            atlas = _match_atlas_entry(tw)
            if atlas:
                chosen = _normalize_world_record(name=atlas["name"], atlas=atlas)
                reason = f"Matched requested world {atlas['name']} from atlas."

    if chosen is None:
        best_score = -1
        for w in worlds:
            score = 0
            wname = w["name"]
            for theme in w.get("themes") or ():
                t_tok = theme.replace("_", " ").lower()
                if t_tok and t_tok in text_low:
                    score += 3
            for kw in _THEME_EXTRA_WEIGHTS.get(wname, ()):
                if kw in text_low:
                    score += 5
            if wname.lower() in text_low:
                score += 12
            if wname == "Willow Creek":
                score += 1  # gentle default tie-breaker for everyday slice-of-life cards
            if score > best_score:
                best_score = score
                chosen = w
        if chosen is None:
            chosen = worlds[0]
        reason = (
            f"Best thematic match ({chosen['name']}, score={best_score}) from available worlds."
            if best_score > 1
            else f"Default cozy grounding in {chosen['name']}."
        )

    return {
        "world": chosen,
        "home_world": chosen["name"],
        "home_neighborhood": _pick_neighborhood_name(chosen, text_low),
        "home_lot": _pick_lot_name(chosen, text_low),
        "reason": reason,
    }


def _pick_neighborhood_name(world: dict[str, Any], text_low: str) -> str:
    nhs = list(world.get("neighborhoods") or [])
    if not nhs:
        return world.get("name") or ""
    for nh in nhs:
        if nh.lower() in text_low:
            return nh
    if any(k in text_low for k in ("art", "gallery", "paint", "studio")) and "Arts Quarter" in nhs:
        return "Arts Quarter"
    if any(k in text_low for k in ("fashion", "model", "karaoke", "club")) and "Fashion District" in nhs:
        return "Fashion District"
    if any(k in text_low for k in ("rich", "wealth", "ceo", "penthouse", "luxury")) and "Uptown" in nhs:
        return "Uptown"
    if any(k in text_low for k in ("market", "spice", "cook", "chef", "street")) and "Spice Market" in nhs:
        return "Spice Market"
    return nhs[0]


def _pick_lot_name(world: dict[str, Any], text_low: str) -> str:
    real_lots = [str(l.get("name") or "").strip() for l in (world.get("lots") or []) if str(l.get("name") or "").strip()]
    iconic = [str(v).strip() for v in (world.get("iconic_venues") or []) if str(v).strip()]
    pool = real_lots or iconic
    if not pool:
        return ""
    keyword_map = (
        (("coffee", "cafe", "tea", "boba", "book"), ("cafe", "coffee", "archive", "library", "thriftea")),
        (("bar", "pub", "drink", "bartend", "whiskey"), ("bar", "pub", "saloon", "juice", "llama", "lounge", "warble")),
        (("club", "dj", "dance", "party", "music"), ("club", "velvet", "disco", "lounge", "warble", "pop")),
        (("book", "library", "study", "archive", "research"), ("library", "archive")),
        (("art", "gallery", "paint", "museum"), ("gallery", "museum", "studio")),
        (("park", "nature", "walk", "garden", "picnic"), ("park", "meadow", "glen", "garden")),
    )
    for triggers, targets in keyword_map:
        if any(t in text_low for t in triggers):
            for lot in pool:
                ll = lot.lower()
                if any(tgt in ll for tgt in targets):
                    return lot
    return pool[0]


def _parse_wpp_blocks(text: str) -> tuple[str, list[str]]:
    """Convert legacy W++ pseudo-code blocks into compact readable PList lines."""
    converted_lines: list[str] = []

    def _replace(match: re.Match[str]) -> str:
        body = match.group(1)
        pairs: list[str] = []
        for pmatch in _WPP_PAIR_RE.finditer(body):
            key = pmatch.group(1).strip(" _")
            raw_vals = pmatch.group(2)
            vals = [v.strip().strip("\"'") for v in re.split(r"\s*\+\s*|,", raw_vals)]
            vals = [v for v in vals if v]
            if key and vals:
                pairs.append(f"{key}: {', '.join(vals)}")
        if pairs:
            converted_lines.extend(pairs)
            return "[" + "; ".join(pairs) + "]"
        return match.group(0)

    cleaned = _WPP_BLOCK_RE.sub(_replace, text)
    return cleaned, converted_lines


def clean_broken_text(text: str) -> tuple[str, list[str]]:
    """Deterministically repair HTML artifacts, zero-width chars, legacy macros, W++, and OOC junk."""
    if not text:
        return "", []
    fixes: list[str] = []
    out = str(text)

    if _ZERO_WIDTH_RE.search(out):
        out = _ZERO_WIDTH_RE.sub("", out)
        fixes.append("removed_zero_width_chars")

    if "&lt;" in out or "&gt;" in out or "&amp;" in out or "&quot;" in out or "&#" in out:
        unesc = html.unescape(out)
        if unesc != out:
            out = unesc
            fixes.append("unescaped_html_entities")

    if _HTML_BR_RE.search(out) or _HTML_TAG_RE.search(out):
        out = _HTML_BR_RE.sub("\n", out)
        out = _HTML_TAG_RE.sub("", out)
        fixes.append("stripped_html_tags")

    if _LEGACY_USER_RE.search(out):
        out = _LEGACY_USER_RE.sub("{{user}}", out)
        fixes.append("normalized_user_macro")
    if _LEGACY_CHAR_RE.search(out):
        out = _LEGACY_CHAR_RE.sub("{{char}}", out)
        fixes.append("normalized_char_macro")

    if _WPP_BLOCK_RE.search(out):
        out, _ = _parse_wpp_blocks(out)
        fixes.append("converted_wpp_pseudocode")

    if _OOC_BOILERPLATE_RE.search(out):
        out = _OOC_BOILERPLATE_RE.sub("", out)
        fixes.append("removed_ooc_boilerplate")

    # Normalize line endings & collapse runaway whitespace
    out = out.replace("\r\n", "\n").replace("\r", "\n")
    out = re.sub(r"[ \t]+\n", "\n", out)
    out = re.sub(r"\n{3,}", "\n\n", out)
    out = re.sub(r"[ \t]{2,}", " ", out)
    return out.strip(), fixes


def diagnose_character_card(card: cards.CharacterCard) -> list[str]:
    """Identify structural, formatting, macro, and Sims 4 integration issues on a card."""
    issues: list[str] = []
    combined = "\n".join([
        card.description,
        card.personality,
        card.scenario,
        card.first_mes,
        card.mes_example,
        card.system_prompt,
        card.post_history_instructions,
    ])
    if _LEGACY_USER_RE.search(combined) or _LEGACY_CHAR_RE.search(combined):
        issues.append("legacy_macros")
    if _HTML_BR_RE.search(combined) or _HTML_TAG_RE.search(combined) or "&quot;" in combined or "&#39;" in combined:
        issues.append("html_artifacts")
    if _WPP_BLOCK_RE.search(combined):
        issues.append("wpp_pseudocode")
    if _STATIC_OUTFIT_CLAUSE_RE.search(card.description):
        issues.append("hardcoded_static_outfit")
    if not _LOOK_MACRO_PRESENT_RE.search(card.description):
        issues.append("missing_dynamic_appearance_macro")
    if not card.personality.strip():
        issues.append("empty_personality")
    if not card.scenario.strip():
        issues.append("empty_scenario")
    if not card.mes_example.strip():
        issues.append("empty_mes_example")
    elif "<START>" not in card.mes_example:
        issues.append("broken_example_delimiters")
    if _USER_HIJACK_RE.search(card.system_prompt + "\n" + card.post_history_instructions):
        issues.append("user_hijack_instruction")
    if _OOC_BOILERPLATE_RE.search(combined):
        issues.append("ooc_boilerplate")
    if _card_total_tokens(card) > 1200:
        issues.append("excessive_bloat")
    if not card.sidecar.appearance_tags or not card.sidecar.trait_hints:
        issues.append("missing_sidecar_metadata")
    return issues


def extract_sidecar_hints_from_card(card: cards.CharacterCard) -> dict[str, Any]:
    """Extract Sims 4 age, gender, appearance tags, and trait hints from raw card text."""
    blob = "\n".join([card.description, card.personality, card.first_mes, " ".join(card.tags)])
    low = blob.lower()

    # Gender
    gender = card.sidecar.gender or "female"
    if not card.sidecar.appearance_tags and not card.sidecar.sim_id:
        male_hits = len(re.findall(r"\b(?:he|him|his|himself|man|boy|male|guy|gentleman)\b", low))
        female_hits = len(re.findall(r"\b(?:she|her|hers|herself|woman|girl|female|lady)\b", low))
        if male_hits > female_hits + 1:
            gender = "male"
        elif female_hits > male_hits + 1:
            gender = "female"

    # Age
    age = card.sidecar.age or "young_adult"
    age_match = re.search(r"\b(?:age[:\s]+|aged\s+)?(\d{2})\s*(?:years?\s*old|yo|y/o)?\b", low)
    if age_match:
        try:
            num_age = int(age_match.group(1))
            if 13 <= num_age <= 17:
                age = "teen"
            elif 18 <= num_age <= 32:
                age = "young_adult"
            elif 33 <= num_age <= 59:
                age = "adult"
            elif 60 <= num_age <= 120:
                age = "elder"
        except ValueError:
            pass
    elif any(w in low for w in ("high school", "teenager", "adolescent")):
        age = "teen"
    elif any(w in low for w in ("elderly", "retired", "grandfather", "grandmother")):
        age = "elder"

    # Appearance tags (hair, eyes, garments extracted before stripping static outfit text)
    tags: list[str] = []
    seen_tags: set[str] = set()

    def _add_tag(raw_t: str) -> None:
        t = re.sub(r"\s+", " ", raw_t.strip(" ,.;:")).lower()
        if t and len(t) >= 3 and t not in seen_tags:
            seen_tags.add(t)
            tags.append(t)

    for existing in card.sidecar.appearance_tags:
        _add_tag(existing)
    for m in _HAIR_EXTRACT_RE.finditer(blob):
        _add_tag(m.group(1))
    for m in _EYES_EXTRACT_RE.finditer(blob):
        _add_tag(m.group(1))
    for m in _GARMENT_EXTRACT_RE.finditer(card.description):
        _add_tag(m.group(1))

    # Trait hints
    trait_hints: list[str] = list(card.sidecar.trait_hints)
    seen_traits = {t.lower() for t in trait_hints}
    for trait_name, keywords in _SIMS4_TRAIT_KEYWORDS.items():
        if len(trait_hints) >= 5:
            break
        if trait_name.lower() in seen_traits:
            continue
        if any(re.search(r"\b" + re.escape(kw) + r"\b", low) for kw in keywords):
            trait_hints.append(trait_name)
            seen_traits.add(trait_name.lower())

    return {
        "age": age,
        "gender": gender,
        "appearance_tags": tags[:14],
        "trait_hints": trait_hints[:4],
    }


def strip_static_outfit_text(text: str) -> tuple[str, bool]:
    """Remove hardcoded static clothing clauses so live ``{{char_appearance}}`` wins."""
    if not text:
        return "", False
    if not _STATIC_OUTFIT_CLAUSE_RE.search(text):
        return text, False
    cleaned = _STATIC_OUTFIT_CLAUSE_RE.sub("", text)
    cleaned = re.sub(r",\s*,+", ", ", cleaned)
    cleaned = re.sub(r",\s*([.;:!?])", r"\1", cleaned)
    cleaned = re.sub(r"\(\s*\)", "", cleaned)
    cleaned = re.sub(r"\s+([,.;:!?])", r"\1", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned)
    cleaned = re.sub(r"(?m)^[,;:\s]+$", "", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned, True


def repair_mes_example(
    raw: str,
    char_name: str,
    *,
    traits: list[str] | None = None,
    home_world: str = "Willow Creek",
) -> tuple[str, bool]:
    """Ensure Ali:Chat ``<START>`` + ``{{user}}:`` / ``{{char}}:`` formatting."""
    text = (raw or "").strip()
    changed = False
    if text:
        cleaned, _ = clean_broken_text(text)
        if cleaned != text:
            text = cleaned
            changed = True
        if char_name:
            name_pat = re.compile(r"(?m)^" + re.escape(char_name) + r"\s*:")
            if name_pat.search(text):
                text = name_pat.sub("{{char}}:", text)
                changed = True
        if re.search(r"(?m)^User\s*:", text, re.IGNORECASE):
            text = re.sub(r"(?m)^User\s*:", "{{user}}:", text, flags=re.IGNORECASE)
            changed = True
        if "<START>" not in text:
            text = "<START>\n" + text
            changed = True
        return text, changed

    # Synthesize concise Ali:Chat starter examples if completely missing
    trait_str = ", ".join((traits or ["observant", "grounded"])[:2]).lower()
    synthesized = (
        "<START>\n"
        "{{user}}: \"You look right at home here.\"\n"
        "{{char}}: *glances around briefly before meeting {{user}}'s eyes with an easy smirk* "
        f"\"Depends on the day — {home_world} grows on you once you know which corners stay quiet.\"\n"
        "<START>\n"
        "{{user}}: *steps a little closer and asks what's on their mind*\n"
        "{{char}}: *shifts weight, keeping a relaxed posture* "
        f"\"Honestly? Being {trait_str} makes it hard to ignore the little things people miss.\""
    )
    return synthesized, True


def _merge_sidecar(
    existing: cards.Sims4CardSidecar,
    extracted: dict[str, Any],
    *,
    home_world: str = "",
    home_neighborhood: str = "",
    home_lot: str = "",
    adapted_format: str = "",
) -> cards.Sims4CardSidecar:
    """Merge extracted hints conservatively while preserving every user-pinned CAS/Sim field."""
    update: dict[str, Any] = {}
    if extracted.get("age") and not existing.sim_id:
        update["age"] = str(extracted["age"])
    if extracted.get("gender") and not existing.sim_id:
        update["gender"] = str(extracted["gender"])
    if extracted.get("appearance_tags"):
        merged_app = list(existing.appearance_tags)
        seen = {t.lower() for t in merged_app}
        for t in extracted["appearance_tags"]:
            ts = str(t).strip()
            if ts and ts.lower() not in seen:
                merged_app.append(ts)
                seen.add(ts.lower())
        update["appearance_tags"] = merged_app[:16]
    if extracted.get("trait_hints"):
        merged_traits = list(existing.trait_hints)
        seen_tr = {t.lower() for t in merged_traits}
        for t in extracted["trait_hints"]:
            ts = str(t).strip()
            if ts and ts.lower() not in seen_tr:
                merged_traits.append(ts)
                seen_tr.add(ts.lower())
        update["trait_hints"] = merged_traits[:4]
    if extracted.get("voice") and existing.voice == "default":
        update["voice"] = str(extracted["voice"])
    if extracted.get("walkstyle") and existing.walkstyle == "default":
        update["walkstyle"] = str(extracted["walkstyle"])
    if home_world:
        update["home_world"] = home_world
    if home_neighborhood:
        update["home_neighborhood"] = home_neighborhood
    if home_lot:
        update["home_lot"] = home_lot
    if adapted_format:
        update["adapted_format"] = adapted_format
    return existing.model_copy(update=update)


def _upsert_world_anchor_lore(
    existing_book: dict[str, Any] | None,
    *,
    char_name: str,
    home_world: str,
    home_neighborhood: str,
    home_lot: str,
    world_vibe: str,
    custom_entry: dict[str, Any] | None = None,
    adapted_entries: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    book = dict(existing_book) if isinstance(existing_book, dict) else {"name": f"{char_name} Worldbook", "entries": {}}
    raw_entries = book.get("entries")
    entries_list: list[dict[str, Any]] = (
        [dict(v) for v in raw_entries.values() if isinstance(v, dict)]
        if isinstance(raw_entries, dict)
        else [dict(v) for v in (raw_entries or []) if isinstance(v, dict)]
    )

    if adapted_entries:
        by_uid = {str(e.get("uid")): idx for idx, e in enumerate(entries_list) if e.get("uid") is not None}
        for upd in adapted_entries:
            if not isinstance(upd, dict) or not str(upd.get("content") or "").strip():
                continue
            uid = str(upd.get("uid"))
            if uid in by_uid:
                entries_list[by_uid[uid]]["content"] = str(upd["content"]).strip()

    # Remove prior Sims 4 World Anchor entry to keep re-adaptation idempotent
    entries_list = [
        e for e in entries_list
        if str(e.get("comment") or "").strip().lower() != "sims 4 world anchor"
    ]

    anchor_content = (
        str(custom_entry.get("content") or "").strip()
        if isinstance(custom_entry, dict) and str(custom_entry.get("content") or "").strip()
        else (
            f"{char_name} lives in {home_neighborhood}, {home_world}"
            + (f" and frequents {home_lot}" if home_lot else "")
            + f". {world_vibe}"
        ).strip()
    )
    anchor_keys = (
        [str(k).strip() for k in (custom_entry.get("keys") or []) if str(k).strip()]
        if isinstance(custom_entry, dict) and custom_entry.get("keys")
        else [k for k in (home_world, home_neighborhood, home_lot) if k]
    )
    entries_list.append({
        "uid": len(entries_list) + 100,
        "key": anchor_keys,
        "keysecondary": [],
        "comment": "Sims 4 World Anchor",
        "content": anchor_content,
        "constant": True,
        "selective": False,
        "order": 15,
        "enabled": True,
    })

    book["entries"] = {str(i): entry for i, entry in enumerate(entries_list)}
    return book


_DEFAULT_POST_HISTORY = (
    "Stay 100% in character as {{char}}. Never write dialogue, thoughts, or actions for {{user}}. "
    "Treat [Current Scene] and {{char}}'s live outfit ({{char_outfit}}) as physical reality."
)


def _format_description_by_style(
    *,
    style: str,
    name: str,
    age: str,
    gender: str,
    home_world: str,
    home_neighborhood: str,
    home_lot: str,
    traits: list[str],
    core_bio: str,
) -> str:
    loc_str = ", ".join(p for p in (home_neighborhood, home_world) if p)
    hangout = f"; Usual spot: {home_lot}" if home_lot else ""
    trait_part = f"; Traits: {', '.join(traits)}" if traits else ""
    bio_clean = core_bio.strip()
    if bio_clean and not _LOOK_MACRO_PRESENT_RE.search(bio_clean):
        if style == "compact_plist":
            return (
                f"[{name}: {age.replace('_', ' ')} {gender}; Home: {loc_str}{hangout}{trait_part}; "
                f"Look: {{{{char_appearance}}}}; Outfit: {{{{char_outfit}}}}]\n{bio_clean}"
            ).strip()
        if style == "jed_prose":
            parts = [
                f"{name} is a {age.replace('_', ' ')} {gender} living in {loc_str}"
                + (f", often found at {home_lot}" if home_lot else "")
                + ".",
                bio_clean,
                "Current appearance: {{char_appearance}} (wearing {{char_outfit}}).",
            ]
            return "\n\n".join(p for p in parts if p).strip()
        # Default: plist_alichat (PList fact header + concise JED core)
        plist_header = (
            f"[{name}; Identity: {age.replace('_', ' ')} {gender}; Home: {loc_str}{hangout}"
            f"{trait_part}; Current look: {{{{char_appearance}}}}]"
        )
        return f"{plist_header}\n{bio_clean}".strip()
    return bio_clean


def format_card_deterministic(
    card: cards.CharacterCard,
    *,
    world_selection: dict[str, Any],
    format_style: str = "plist_alichat",
    story_mode: str = "preserve_reground",
) -> tuple[cards.CharacterCard, list[str], str]:
    """Repair and adapt a V2 CharacterCard deterministically with zero LLM cost."""
    fixes: list[str] = []
    style = format_style if format_style in FORMAT_STYLES else "plist_alichat"

    extracted = extract_sidecar_hints_from_card(card)
    clean_desc, f_desc = clean_broken_text(card.description)
    clean_pers, f_pers = clean_broken_text(card.personality)
    clean_scen, f_scen = clean_broken_text(card.scenario)
    clean_first, f_first = clean_broken_text(card.first_mes)
    clean_sys, f_sys = clean_broken_text(card.system_prompt)
    clean_post, f_post = clean_broken_text(card.post_history_instructions)
    fixes.extend(f_desc + f_pers + f_scen + f_first + f_sys + f_post)

    clean_desc, stripped_outfit = strip_static_outfit_text(clean_desc)
    if stripped_outfit:
        fixes.append("converted_static_outfit_to_dynamic_macro")

    home_world = str(world_selection.get("home_world") or "Willow Creek")
    home_neighborhood = str(world_selection.get("home_neighborhood") or home_world)
    home_lot = str(world_selection.get("home_lot") or "")
    world_vibe = str((world_selection.get("world") or {}).get("vibe") or "")

    traits = list(extracted.get("trait_hints") or ())
    new_desc = _format_description_by_style(
        style=style,
        name=card.name,
        age=str(extracted.get("age") or "young_adult"),
        gender=str(extracted.get("gender") or "female"),
        home_world=home_world,
        home_neighborhood=home_neighborhood,
        home_lot=home_lot,
        traits=traits,
        core_bio=clean_desc,
    )
    if not _LOOK_MACRO_PRESENT_RE.search(new_desc):
        new_desc = f"{new_desc}\nCurrent appearance: {{{{char_appearance}}}}."
    fixes.append("injected_dynamic_appearance_macro")

    if not clean_pers:
        clean_pers = ", ".join(traits) if traits else "Observant, grounded, distinctive voice."
        fixes.append("synthesized_personality")

    loc_phrase = f"{home_lot}, {home_neighborhood} ({home_world})" if home_lot else f"{home_neighborhood}, {home_world}"
    if story_mode == "current_lot":
        new_scen = (
            f"Meeting {{{{user}}}} right now at {{{{location}}}} in {{{{world}}}} "
            f"during {{{{time}}}} ({{{{weather}}}}). {clean_scen}"
        ).strip()
        fixes.append("grounded_scenario_to_current_lot")
    elif not clean_scen or home_world.lower() not in clean_scen.lower():
        new_scen = (
            f"{card.name} and {{{{user}}}} cross paths at {loc_phrase}. "
            + (clean_scen if clean_scen else "It is a relaxed moment to talk and see where the connection leads.")
        ).strip()
        fixes.append("grounded_scenario_to_sims4_world")
    else:
        new_scen = clean_scen

    new_first = clean_first
    if not new_first:
        new_first = (
            f"*glances over as {{{{user}}}} steps into {home_lot or home_neighborhood}* "
            "\"Didn't expect to run into you here today.\""
        )
        fixes.append("synthesized_first_mes")

    new_examples, ex_changed = repair_mes_example(
        card.mes_example,
        card.name,
        traits=traits,
        home_world=home_world,
    )
    if ex_changed:
        fixes.append("repaired_or_synthesized_alichat_examples")

    if _USER_HIJACK_RE.search(clean_post) or not clean_post:
        new_post = _DEFAULT_POST_HISTORY
        fixes.append("set_recency_post_history_rules")
    else:
        new_post = clean_post

    new_book = _upsert_world_anchor_lore(
        card.character_book,
        char_name=card.name,
        home_world=home_world,
        home_neighborhood=home_neighborhood,
        home_lot=home_lot,
        world_vibe=world_vibe,
    )
    fixes.append("added_world_anchor_lore")

    new_sidecar = _merge_sidecar(
        card.sidecar,
        extracted,
        home_world=home_world,
        home_neighborhood=home_neighborhood,
        home_lot=home_lot,
        adapted_format=style,
    )
    new_ext = dict(card.extensions)
    new_ext["sims4_st"] = {
        "adapted": True,
        "format": style,
        "story_mode": story_mode,
        "home_world": home_world,
        "home_neighborhood": home_neighborhood,
        "home_lot": home_lot,
        "dynamic_appearance": True,
    }

    adapted_card = card.model_copy(
        update={
            "description": new_desc,
            "personality": clean_pers,
            "scenario": new_scen,
            "first_mes": new_first,
            "mes_example": new_examples,
            "system_prompt": clean_sys,
            "post_history_instructions": new_post,
            "character_book": new_book,
            "extensions": new_ext,
            "sidecar": new_sidecar,
        }
    )
    dedup_fixes = list(dict.fromkeys(fixes))
    fit_summary = f"Grounded {card.name} in {loc_phrase}. {world_selection.get('reason', '')}".strip()
    return adapted_card, dedup_fixes, fit_summary


def _extract_json_dict(raw_text: str) -> dict[str, Any] | None:
    text = (raw_text or "").strip()
    if not text:
        return None
    fenced = _CODE_FENCE_RE.search(text)
    if fenced:
        text = fenced.group(1).strip()
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start >= 0 and end > start:
            try:
                obj = json.loads(text[start:end + 1])
                return obj if isinstance(obj, dict) else None
            except json.JSONDecodeError:
                return None
    return None


def _build_adapter_llm_prompt(
    card: cards.CharacterCard,
    *,
    format_style: str,
    story_mode: str,
    world_map: dict[str, Any],
    world_selection: dict[str, Any],
    issues: list[str],
    custom_instructions: str = "",
) -> tuple[str, str]:
    style_specs = {
        "plist_alichat": (
            "FORMAT = plist_alichat (Sims 4-ST Hybrid Gold Standard):\n"
            "- `description`: Start with a compact PList header `[Name; Identity: ...; Home: <neighborhood>, <world>; "
            "Usual spot: <lot>; Current look: {{char_appearance}}; Outfit: {{char_outfit}}]` followed by 2-4 tight "
            "JED-style prose sentences covering backstory, motivation, quirks, and Sims 4 world ties. NO redundant trait lists, NO static clothing.\n"
            "- `mes_example`: Write 2-3 punchy Ali:Chat `<START>` exchanges showing exact voice, rhythm, subtext, humor, "
            "and *physical beats* using `{{user}}:` and `{{char}}:`."
        ),
        "jed_prose": (
            "FORMAT = jed_prose (Justified Enhanced Description for large frontier models):\n"
            "- `description`: Natural, tight prose explaining identity, motivations, conflicts, and Sims 4 world roots. "
            "Include `Current appearance: {{char_appearance}} (wearing {{char_outfit}}).` as a single clean line. NO static clothing.\n"
            "- `mes_example`: 2 crisp `<START>` dialogue examples anchoring voice and tone."
        ),
        "compact_plist": (
            "FORMAT = compact_plist (Ultra-compact token-budget mode):\n"
            "- `description`: Tight bracketed PList covering immutable facts, home world/lot, core motive, and `Look: {{char_appearance}}; Outfit: {{char_outfit}}`.\n"
            "- `mes_example`: 1-2 short `<START>` Ali:Chat exchanges showing voice."
        ),
    }

    story_instructions = {
        "preserve_reground": (
            "Preserve the character's core identity, personality, voice, tropes, and relationships faithfully, "
            "but translate non-Sims places, franchises, and lore organically into the chosen Sims 4 world, neighborhood, and lots."
        ),
        "slice_of_life": (
            "Adapt the character into a grounded, realistic everyday Sims 4 resident in the chosen world/neighborhood, "
            "softening extreme sci-fi/fantasy elements into relatable Sims 4 equivalents (careers, hobbies, occult lore if fitting)."
        ),
        "current_lot": (
            "Anchor the character's scenario and opening beat directly to the player's current live lot, using `{{location}}`, "
            "`{{world}}`, `{{time}}`, and `{{weather}}` macros cleanly."
        ),
    }

    candidate_worlds = []
    for w in (world_map.get("worlds") or [])[:12]:
        lots_preview = ", ".join(l["name"] for l in (w.get("lots") or [])[:6]) or ", ".join((w.get("iconic_venues") or [])[:4])
        nh_preview = ", ".join((w.get("neighborhoods") or [])[:4])
        candidate_worlds.append(f"- {w['name']} ({w['pack']}): neighborhoods=[{nh_preview}]; lots=[{lots_preview}]; vibe={w['vibe']}")

    wb_notes = []
    for wb in (world_map.get("worldbooks") or [])[:3]:
        if wb.get("highlights"):
            wb_notes.append(f"Worldbook '{wb['name']}': " + " | ".join(wb["highlights"][:3]))

    system_prompt = (
        "You are an expert SillyTavern V2 Character Card architect and Sims 4 lore adapter.\n"
        "Rewrite and repair the supplied card for the Sims 4-ST ecosystem.\n\n"
        f"{style_specs.get(format_style, style_specs['plist_alichat'])}\n\n"
        "HARD RULES:\n"
        "1. DYNAMIC APPEARANCE: NEVER hardcode clothing outfits in `description` or `first_mes` (they conflict with live Sims 4 CAS changes). "
        "Put `{{char_appearance}}` (and/or `{{char_outfit}}`) in `description`, and move ALL original visual descriptors "
        "(hair, eyes, build, skin, style, original clothing items) into `sidecar.appearance_tags`.\n"
        "2. AUTO-REPAIR: Fix typos, broken grammar, truncations, HTML tags, legacy macros (`<USER>`/`<BOT>` -> `{{user}}`/`{{char}}`), "
        "W++ pseudo-code, OOC AI boilerplate, and bloat. Never write dialogue or actions for `{{user}}`.\n"
        "3. WORLD GROUNDING: " + story_instructions.get(story_mode, story_instructions["preserve_reground"]) + "\n"
        "4. Return ONLY valid JSON matching this exact schema:\n"
        "{\n"
        '  "description": "...",\n'
        '  "personality": "concise non-redundant trait summary",\n'
        '  "scenario": "Sims 4 world-grounded scenario",\n'
        '  "first_mes": "vivid opening beat without static outfit or user puppeting",\n'
        '  "mes_example": "<START>\\n{{user}}: ...\\n{{char}}: ...",\n'
        '  "post_history_instructions": "short recency rule keeping {{char}} in character and respecting live {{char_outfit}}",\n'
        '  "tags": ["concise", "tags"],\n'
        '  "sidecar": {\n'
        '    "age": "young_adult|adult|teen|elder",\n'
        '    "gender": "female|male",\n'
        '    "appearance_tags": ["long wavy brown hair", "hazel eyes", "cream cardigan", "..."],\n'
        '    "trait_hints": ["up to 3 real Sims 4 CAS trait names"],\n'
        '    "voice": "short voice descriptor",\n'
        '    "walkstyle": "default",\n'
        '    "home_world": "...",\n'
        '    "home_neighborhood": "...",\n'
        '    "home_lot": "..."\n'
        "  },\n"
        '  "world_anchor_lore": {"comment": "Sims 4 World Anchor", "keys": ["..."], "content": "1-2 concise sentences"},\n'
        '  "fixes_applied": ["short summary of each repair made"],\n'
        '  "world_fit_summary": "1 sentence explaining why this world/lot fits"\n'
        "}"
    )

    user_prompt = (
        f"Recommended world fit: {world_selection['home_world']} / {world_selection['home_neighborhood']} / {world_selection['home_lot']} "
        f"({world_selection.get('reason', '')})\n"
        f"Detected issues: {', '.join(issues) if issues else 'none'}\n"
        + (f"User instructions: {custom_instructions.strip()}\n" if custom_instructions.strip() else "")
        + "\nAvailable Sims 4 Worlds:\n"
        + "\n".join(candidate_worlds)
        + ("\n\nExisting Worldbook Lore:\n" + "\n".join(wb_notes) if wb_notes else "")
        + "\n\nORIGINAL CARD:\n"
        + json.dumps(
            {
                "name": card.name,
                "description": card.description,
                "personality": card.personality,
                "scenario": card.scenario,
                "first_mes": card.first_mes,
                "mes_example": card.mes_example,
                "system_prompt": card.system_prompt,
                "post_history_instructions": card.post_history_instructions,
                "tags": card.tags,
                "existing_sidecar": {
                    "age": card.sidecar.age,
                    "gender": card.sidecar.gender,
                    "appearance_tags": card.sidecar.appearance_tags,
                    "trait_hints": card.sidecar.trait_hints,
                },
            },
            ensure_ascii=False,
        )
    )
    return system_prompt, user_prompt


async def adapt_character_card(
    card_or_id: cards.CharacterCard | str,
    *,
    config: RoleplayConfig,
    llm: LLMClient,
    home: Path | str | None = None,
    format_style: str = "plist_alichat",
    target_world: str = "auto",
    story_mode: str = "preserve_reground",
    live_world_map: dict[str, Any] | None = None,
    live_scene: dict[str, Any] | None = None,
    custom_instructions: str = "",
    save: bool = True,
    backup: bool = True,
    generate_look: bool = False,
    dry_run: bool = False,
    live_casp_validator: Callable[[list[int]], Awaitable[dict[int, int] | None]] | None = None,
) -> dict[str, Any]:
    """Adapt a SillyTavern V2 Character Card to the Sims 4-ST ecosystem."""
    style = format_style if format_style in FORMAT_STYLES else "plist_alichat"
    smode = story_mode if story_mode in STORY_MODES else "preserve_reground"

    card_path: Path | None = None
    existing_raw: dict[str, Any] | None = None
    if isinstance(card_or_id, str):
        card_path = cards.find_character_card_path(card_or_id, home)
        existing_raw = cards.read_raw_character_card(card_path)
        card = cards.load_character_card(card_path)
    else:
        card = card_or_id
        try:
            card_path = cards.find_character_card_path(card.card_id, home)
            existing_raw = cards.read_raw_character_card(card_path)
        except FileNotFoundError:
            card_path = None

    tokens_before = _card_total_tokens(card)
    issues_detected = diagnose_character_card(card)

    effective_world_map = dict(live_world_map) if isinstance(live_world_map, dict) else {}
    if isinstance(live_scene, dict) and isinstance(live_scene.get("lot"), dict) and not effective_world_map.get("current_lot"):
        effective_world_map["current_lot"] = dict(live_scene["lot"])
    world_map = await asyncio.to_thread(
        resolve_available_world_map,
        home,
        live_world_map=effective_world_map or None,
    )

    card_text = "\n".join([card.description, card.personality, card.scenario, card.first_mes, " ".join(card.tags)])
    world_selection = select_best_world(
        card_text,
        world_map,
        target_world=target_world,
        story_mode=smode,
    )

    adapted_card, fixes_applied, fit_summary = format_card_deterministic(
        card,
        world_selection=world_selection,
        format_style=style,
        story_mode=smode,
    )
    used_llm = False
    model_used = "deterministic"

    # Attempt LLM deep rewrite when configured (never send JSON adaptation prompt to DryRunLLMClient!)
    profile = config.current_profile()
    tier = profile.standard
    if tier.provider == "dry_run":
        for cand in (profile.cheap, profile.summarizer):
            if cand.provider != "dry_run":
                tier = cand
                break
    provider = config.providers.get(tier.provider) or ProviderConfig(base_url="")

    if not dry_run and not isinstance(llm, DryRunLLMClient) and tier.provider != "dry_run" and provider.base_url:
        sys_prompt, user_prompt = _build_adapter_llm_prompt(
            card,
            format_style=style,
            story_mode=smode,
            world_map=world_map,
            world_selection=world_selection,
            issues=issues_detected,
            custom_instructions=custom_instructions,
        )
        tok_cap = 3072 if is_reasoning_model_id(tier.model) else 2048
        adapter_tier = tier.model_copy(
            update={"max_tokens": max(int(tier.max_tokens or tok_cap), tok_cap), "temperature": 0.45}
        )
        try:
            resp = await llm.chat(
                provider=provider,
                tier=adapter_tier,
                messages=[
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                response_format={"type": "json_object"},
            )
            parsed = _extract_json_dict(resp.content)
            if isinstance(parsed, dict) and str(parsed.get("description") or "").strip():
                used_llm = True
                model_used = resp.model or adapter_tier.model
                llm_desc = str(parsed["description"]).strip()
                if not _LOOK_MACRO_PRESENT_RE.search(llm_desc):
                    llm_desc = f"{llm_desc}\nCurrent appearance: {{{{char_appearance}}}}."
                llm_pers = str(parsed.get("personality") or adapted_card.personality).strip()
                llm_scen = str(parsed.get("scenario") or adapted_card.scenario).strip()
                llm_first = str(parsed.get("first_mes") or adapted_card.first_mes).strip()
                llm_ex_raw = str(parsed.get("mes_example") or adapted_card.mes_example).strip()
                llm_ex, _ = repair_mes_example(
                    llm_ex_raw,
                    card.name,
                    traits=adapted_card.sidecar.trait_hints,
                    home_world=world_selection["home_world"],
                )
                llm_post = str(parsed.get("post_history_instructions") or _DEFAULT_POST_HISTORY).strip()
                llm_tags = (
                    [str(t).strip() for t in parsed["tags"] if str(t).strip()]
                    if isinstance(parsed.get("tags"), list) and parsed["tags"]
                    else list(card.tags)
                )

                raw_sc = parsed.get("sidecar") if isinstance(parsed.get("sidecar"), dict) else {}
                hw = str(raw_sc.get("home_world") or world_selection["home_world"]).strip()
                hnh = str(raw_sc.get("home_neighborhood") or world_selection["home_neighborhood"]).strip()
                hlot = str(raw_sc.get("home_lot") or world_selection["home_lot"]).strip()
                raw_traits = list(raw_sc.get("trait_hints") or [])
                merged_sidecar = _merge_sidecar(
                    card.sidecar,
                    {
                        "age": raw_sc.get("age") or adapted_card.sidecar.age,
                        "gender": raw_sc.get("gender") or adapted_card.sidecar.gender,
                        "appearance_tags": list(raw_sc.get("appearance_tags") or []) + list(adapted_card.sidecar.appearance_tags),
                        "trait_hints": raw_traits if raw_traits else list(adapted_card.sidecar.trait_hints),
                        "voice": raw_sc.get("voice") or "",
                        "walkstyle": raw_sc.get("walkstyle") or "",
                    },
                    home_world=hw,
                    home_neighborhood=hnh,
                    home_lot=hlot,
                    adapted_format=style,
                )

                lore_entry = parsed.get("world_anchor_lore") if isinstance(parsed.get("world_anchor_lore"), dict) else None
                adapted_entries = parsed.get("adapted_lore_entries") if isinstance(parsed.get("adapted_lore_entries"), list) else None
                matched_world = _match_atlas_entry(hw) or world_selection.get("world") or {}
                new_book = _upsert_world_anchor_lore(
                    card.character_book,
                    char_name=card.name,
                    home_world=hw,
                    home_neighborhood=hnh,
                    home_lot=hlot,
                    world_vibe=str(matched_world.get("vibe") or ""),
                    custom_entry=lore_entry,
                    adapted_entries=adapted_entries,
                )
                new_ext = dict(card.extensions)
                new_ext["sims4_st"] = {
                    "adapted": True,
                    "format": style,
                    "story_mode": smode,
                    "home_world": hw,
                    "home_neighborhood": hnh,
                    "home_lot": hlot,
                    "dynamic_appearance": True,
                    "model_used": model_used,
                }
                adapted_card = adapted_card.model_copy(
                    update={
                        "description": llm_desc,
                        "personality": llm_pers,
                        "scenario": llm_scen,
                        "first_mes": llm_first,
                        "mes_example": llm_ex,
                        "post_history_instructions": llm_post,
                        "tags": llm_tags,
                        "character_book": new_book,
                        "extensions": new_ext,
                        "sidecar": merged_sidecar,
                    }
                )
                if isinstance(parsed.get("fixes_applied"), list):
                    llm_fixes = [str(x).strip() for x in parsed["fixes_applied"] if str(x).strip()]
                    fixes_applied = list(dict.fromkeys(fixes_applied + llm_fixes))
                if str(parsed.get("world_fit_summary") or "").strip():
                    fit_summary = str(parsed["world_fit_summary"]).strip()
        except Exception:  # noqa: BLE001 - deterministic adaptation keeps workflow resilient
            used_llm = False
            model_used = "deterministic_fallback"

    backup_path = ""
    saved_card_path = ""
    sidecar_path = ""
    if save and card_path is not None:
        if backup:
            backup_path = str(cards.backup_character_card(card_path, home))
        cards.write_character_card(adapted_card, card_path, existing_raw=existing_raw)
        saved_card_path = str(card_path)
        sidecar_path = str(cards.save_card_sidecar(adapted_card.card_id, adapted_card.sidecar, home))

    generated_look: dict[str, Any] | None = None
    if generate_look:
        generated_look = await cas_generator.auto_generate_card_look(
            adapted_card,
            config=config,
            llm=llm,
            home=home,
            live_validator=live_casp_validator,
        )

    tokens_after = _card_total_tokens(adapted_card)
    out: dict[str, Any] = {
        "ok": True,
        "card_id": adapted_card.card_id,
        "name": adapted_card.name,
        "card_path": saved_card_path,
        "sidecar_path": sidecar_path,
        "backup_path": backup_path,
        "has_backup": cards.has_card_backup(adapted_card.card_id, home),
        "used_llm": used_llm,
        "model_used": model_used,
        "format_style": style,
        "story_mode": smode,
        "world_source": world_map.get("source", "base_fallback"),
        "target_world": adapted_card.sidecar.home_world,
        "home_neighborhood": adapted_card.sidecar.home_neighborhood,
        "home_lot": adapted_card.sidecar.home_lot,
        "issues_detected": issues_detected,
        "fixes_applied": fixes_applied,
        "world_fit_summary": fit_summary,
        "tokens_before": tokens_before,
        "tokens_after": tokens_after,
        "dynamic_appearance_enabled": bool(_LOOK_MACRO_PRESENT_RE.search(adapted_card.description)),
        "extracted_appearance_tags": list(adapted_card.sidecar.appearance_tags),
        "extracted_trait_hints": list(adapted_card.sidecar.trait_hints),
        "preview": {
            "description": adapted_card.description,
            "personality": adapted_card.personality,
            "scenario": adapted_card.scenario,
            "first_mes": adapted_card.first_mes,
            "mes_example": adapted_card.mes_example,
            "post_history_instructions": adapted_card.post_history_instructions,
        },
    }
    if generated_look is not None:
        out["generated_look"] = generated_look
    return out
