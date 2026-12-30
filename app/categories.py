"""Keyword-based category suggestion from caption + hashtags."""
import re

DEFAULT_CATEGORIES = [
    "Food", "Travel", "Fitness", "Music", "Comedy", "Fashion",
    "Tech", "Pets", "Education", "Art", "Sports", "Other",
]

KEYWORDS = {
    "Food": ["food", "recipe", "cooking", "foodie", "baking", "chef", "dinner", "lunch", "breakfast", "dessert", "vegan", "kitchen"],
    "Travel": ["travel", "wanderlust", "trip", "beach", "mountain", "explore", "vacation", "hotel", "roadtrip", "adventure"],
    "Fitness": ["fitness", "gym", "workout", "yoga", "running", "exercise", "fit", "bodybuilding", "cardio", "pilates"],
    "Music": ["music", "song", "singer", "guitar", "piano", "dance", "dj", "cover", "concert", "rap", "beats"],
    "Comedy": ["funny", "comedy", "meme", "memes", "lol", "humor", "prank", "joke", "skit"],
    "Fashion": ["fashion", "outfit", "ootd", "style", "makeup", "beauty", "skincare", "hair", "model"],
    "Tech": ["tech", "coding", "programming", "ai", "gadget", "iphone", "apple", "developer", "software", "setup"],
    "Pets": ["dog", "cat", "puppy", "kitten", "pets", "pet", "dogsofinstagram", "catsofinstagram"],
    "Education": ["learn", "tips", "howto", "tutorial", "education", "facts", "science", "history", "lifehack"],
    "Art": ["art", "drawing", "painting", "artist", "illustration", "design", "photography", "sketch", "diy", "craft"],
    "Sports": ["football", "soccer", "cricket", "basketball", "nba", "sports", "tennis", "f1", "skate", "surf"],
}

_WORD = re.compile(r"[a-z0-9]+")


def extract_hashtags(text: str) -> list[str]:
    return sorted({t.lower() for t in re.findall(r"#(\w+)", text or "")})


def suggest_category(caption: str, hashtags: list[str]) -> str:
    words = _WORD.findall((caption or "").lower()) + [h.lower() for h in hashtags]
    scores = {cat: 0 for cat in KEYWORDS}
    for w in words:
        for cat, kws in KEYWORDS.items():
            if w in kws:
                scores[cat] += 1
    best = max(scores, key=scores.get)
    return best if scores[best] > 0 else "Other"


_GENERIC_TITLE = re.compile(r"^(video|post|reel|photo)\s+by\s+\S+$", re.I)


def nice_title(title: str | None, caption: str | None, limit: int = 90) -> str:
    """Instagram has no real titles (yt-dlp invents "Video by <user>"); prefer the caption's first line."""
    title = (title or "").strip()
    if title and not _GENERIC_TITLE.match(title):
        return title
    for line in (caption or "").splitlines():
        line = re.sub(r"(^|\s)#[\w.]+", " ", line)       # drop hashtags (mentions carry meaning)
        line = " ".join(line.split()).strip(" -–—:|·")
        if len(line) >= 3:
            if len(line) > limit:
                line = line[:limit].rsplit(" ", 1)[0].rstrip(",.;:") + "…"
            return line
    return title or "Instagram video"
