"""Topic tags ("sub categories") for trivia questions.

Each topic has aliases (how players ask for it) and patterns (how questions mention it).
Questions are tagged automatically by matching patterns against the question and answer,
plus their subcategory. Players can then ask for "Harry Potter" or "DBZ" instead of a
broad category like Literature or Anime & Manga.
"""
from __future__ import annotations

import hashlib
import re

from trivia_grading import normalize

# name: (aliases players might say, regex patterns found in question/answer text)
TOPICS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "Harry Potter": (
        ("hogwarts", "wizarding world", "potter"),
        (r"harry potter", r"hogwarts", r"dumbledore", r"voldemort", r"hermione", r"quidditch",
         r"gryffindor", r"slytherin", r"hufflepuff", r"ravenclaw", r"horcrux", r"muggle", r"weasley",
         r"hagrid", r"death eaters?", r"\bdobby\b", r"fantastic beasts", r"parseltongue", r"\bsnape\b"),
    ),
    "Dragon Ball": (
        ("dbz", "dragon ball z", "dragonball", "dragon ball super", "goku"),
        (r"dragon ?ball", r"\bgoku\b", r"\bvegeta\b", r"saiyan", r"\bfrieza\b", r"\bgohan\b",
         r"kamehameha", r"\bbulma\b", r"krillin", r"majin buu", r"\bpiccolo\b"),
    ),
    "Pokémon": (
        ("pokemon", "pikachu"),
        (r"pok[eé]mon", r"pikachu", r"charizard", r"ash ketchum", r"team rocket", r"pok[eé]dex",
         r"bulbasaur", r"squirtle", r"\beevee\b", r"mewtwo", r"jigglypuff", r"\bpok[eé] ?ball"),
    ),
    "Naruto": (("naruto", "naruto shippuden"), (r"\bnaruto\b", r"\bsasuke\b", r"hokage", r"konoha", r"uchiha")),
    "One Piece": (("one piece", "luffy"), (r"one piece", r"\bluffy\b", r"straw hat pirates")),
    "Star Wars": (
        ("star wars", "jedi", "mandalorian"),
        (r"star wars", r"\bjedi\b", r"\bsith\b", r"\bdarth\b", r"skywalker", r"\byoda\b", r"wookiee",
         r"chewbacca", r"death star", r"mandalorian", r"obi-wan", r"lightsaber", r"han solo",
         r"millennium falcon", r"\bgrogu\b", r"\bandor\b", r"tatooine"),
    ),
    "Marvel": (
        ("marvel", "mcu", "avengers", "marvel comics"),
        (r"\bmarvel\b", r"avengers", r"iron man", r"captain america", r"\bthor\b", r"\bhulk\b",
         r"spider-?man", r"x-men", r"wolverine", r"\bthanos\b", r"black panther", r"deadpool",
         r"guardians of the galaxy", r"wakanda", r"tony stark", r"doctor strange", r"black widow"),
    ),
    "DC Comics": (
        ("dc comics", "batman", "superman"),
        (r"\bdc comics\b", r"\bdc\b universe", r"batman", r"superman", r"wonder woman", r"\bjoker\b",
         r"gotham", r"justice league", r"aquaman", r"lex luthor", r"krypton", r"\brobin\b"),
    ),
    "Lord of the Rings": (
        ("lotr", "lord of the rings", "tolkien", "the hobbit", "middle earth"),
        (r"lord of the rings", r"\bhobbits?\b", r"tolkien", r"\bfrodo\b", r"gandalf", r"middle-?earth",
         r"mordor", r"\bsauron\b", r"aragorn", r"\bgollum\b", r"\bbilbo\b", r"rivendell", r"samwise",
         r"rings of power"),
    ),
    "Game of Thrones": (
        ("game of thrones", "house of the dragon", "westeros"),
        (r"game of thrones", r"house of the dragon", r"westeros", r"targaryen", r"lannister",
         r"house stark", r"jon snow", r"daenerys", r"winterfell", r"iron throne", r"king'?s landing",
         r"song of ice and fire"),
    ),
    "The Simpsons": (
        ("simpsons", "the simpsons"),
        (r"simpsons?\b", r"homer simpson", r"\bbart\b", r"lisa simpson", r"marge simpson", r"\bkrusty\b",
         r"ned flanders", r"mr\.? burns", r"\bmoe'?s tavern"),
    ),
    "Friends": (
        ("friends tv", "friends sitcom", "the show friends"),
        (r"\b(tv show|sitcom|series|show) friends\b", r"central perk", r"ross geller", r"rachel green",
         r"chandler bing", r"joey tribbiani", r"monica geller", r"phoebe buffay"),
    ),
    "The Office": (
        ("the office", "dunder mifflin"),
        (r"the office\b", r"dunder mifflin", r"michael scott", r"\bdwight\b", r"jim halpert",
         r"pam beesly", r"\bscranton\b"),
    ),
    "Disney & Pixar": (
        ("disney", "pixar", "disney movies"),
        (r"\bdisney\b", r"\bpixar\b", r"mickey mouse", r"\bfrozen\b", r"\bmoana\b", r"toy story",
         r"lion king", r"little mermaid", r"\bencanto\b", r"inside out", r"finding nemo"),
    ),
    "Nintendo": (
        ("nintendo", "mario", "zelda"),
        (r"nintendo", r"super mario", r"\bmario\b", r"the legend of zelda", r"\bzelda\b", r"hyrule",
         r"donkey kong", r"\bkirby\b", r"smash bros", r"animal crossing", r"metroid", r"\bluigi\b",
         r"\bbowser\b", r"\byoshi\b", r"game ?boy", r"\bwii\b", r"switch 2"),
    ),
    "Minecraft": (("minecraft",), (r"minecraft", r"\bcreepers?\b", r"enderman", r"the nether\b")),
    "Taylor Swift": (("taylor swift", "swifties"), (r"taylor swift", r"swifties", r"eras tour")),
    "The Beatles": (
        ("beatles", "the beatles"),
        (r"beatles", r"john lennon", r"paul mccartney", r"ringo starr", r"george harrison", r"abbey road"),
    ),
    "Star Trek": (
        ("star trek", "trekkie"),
        (r"star trek", r"\bspock\b", r"captain kirk", r"klingons?", r"\bvulcans?\b", r"picard",
         r"starfleet", r"uss enterprise"),
    ),
    "Doctor Who": (("doctor who", "dr who"), (r"doctor who", r"tardis", r"daleks?", r"time lords?")),
    "James Bond": (("james bond", "007"), (r"james bond", r"\b007\b", r"bond girl", r"\bmi6\b")),
    "Shakespeare": (
        ("shakespeare",),
        (r"shakespeare", r"\bhamlet\b", r"macbeth", r"romeo and juliet", r"othello", r"king lear",
         r"globe theatre", r"midsummer night"),
    ),
    "Greek Mythology": (
        ("greek mythology", "greek myths", "greek gods"),
        (r"\bzeus\b", r"\bathena\b", r"\bapollo\b", r"poseidon", r"\bhades\b", r"hercules", r"heracles",
         r"olympus", r"achilles", r"medusa", r"odysseus", r"greek (god|goddess|myth|hero)"),
    ),
    "Norse Mythology": (
        ("norse mythology", "vikings", "norse gods"),
        (r"\bodin\b", r"asgard", r"valhalla", r"\bnorse\b", r"ragnarok", r"yggdrasil", r"\bvikings?\b"),
    ),
    "World War II": (
        ("ww2", "wwii", "world war 2", "world war ii", "second world war"),
        (r"world war (ii|2|two)\b", r"\bww(ii|2)\b", r"second world war", r"\bnazis?\b", r"hitler",
         r"d-day", r"pearl harbor", r"normandy", r"holocaust"),
    ),
    "US Presidents": (
        ("presidents", "us presidents", "american presidents"),
        (r"(u\.?s\.?|american|united states) president", r"president of the united states",
         r"white house", r"oval office", r"abraham lincoln", r"george washington",
         r"president (obama|trump|biden|kennedy|reagan|nixon|roosevelt|lincoln|clinton|bush)"),
    ),
    "Space": (
        ("space", "astronomy", "planets", "nasa"),
        (r"\bnasa\b", r"\bplanets?\b", r"astronauts?", r"solar system", r"\borbit", r"spacex",
         r"\bjupiter\b", r"\bsaturn\b", r"nebula", r"black hole", r"space station", r"\bmars\b",
         r"telescope", r"\bmoon landing\b", r"apollo \d+"),
    ),
    "Dinosaurs": (
        ("dinosaurs", "dinos"),
        (r"dinosaurs?", r"tyrannosaurus", r"t-rex", r"velociraptor", r"triceratops", r"jurassic",
         r"stegosaurus", r"brachiosaurus"),
    ),
    "Soccer": (
        ("soccer", "football soccer", "fifa", "world cup", "premier league"),
        (r"soccer", r"\bfifa\b", r"world cup", r"premier league", r"la liga", r"champions league",
         r"\bmessi\b", r"cristiano ronaldo", r"manchester united", r"real madrid", r"ballon d'?or"),
    ),
    "NFL": (
        ("nfl", "american football", "football", "super bowl"),
        (r"\bnfl\b", r"super bowl", r"touchdown", r"quarterback"),
    ),
    "NBA": (
        ("nba", "basketball"),
        (r"\bnba\b", r"basketball", r"\blakers\b", r"\bceltics\b", r"lebron", r"michael jordan", r"\bwnba\b"),
    ),
    "Baseball": (
        ("baseball", "mlb"),
        (r"baseball", r"\bmlb\b", r"world series", r"home runs?", r"yankees", r"red sox", r"dodgers"),
    ),
    "Olympics": (("olympics", "olympic games"), (r"olympic",)),
    "Food & Drink": (
        ("food", "drinks", "cooking", "food and drink"),
        (r"\bfood\b", r"\bdish\b", r"cuisine", r"\bcheese\b", r"chocolate", r"\bpizza\b", r"\bwine\b",
         r"\bbeer\b", r"cocktail", r"recipe", r"dessert", r"\bsushi\b", r"\bcoffee\b", r"\bpasta\b",
         r"\bcandy\b", r"\bfruit\b", r"\bvegetable"),
    ),
    "Stranger Things": (("stranger things",), (r"stranger things", r"upside down", r"\bhawkins\b", r"demogorgon")),
    "Breaking Bad": (
        ("breaking bad", "better call saul"),
        (r"breaking bad", r"better call saul", r"walter white", r"heisenberg", r"jesse pinkman", r"saul goodman"),
    ),
    "Anime": (("anime", "manga"), (r"\banime\b", r"\bmanga\b")),
    "Sci-Fi": (
        ("sci fi", "scifi", "sci-fi", "science fiction", "sci fi movies", "space opera"),
        (r"science fiction", r"\bsci-?fi\b", r"star wars", r"star trek", r"doctor who", r"\bdune\b",
         r"blade runner", r"the matrix", r"terminator", r"\balien(s)?\b", r"time travel", r"cyborgs?",
         r"isaac asimov", r"philip k\.? dick", r"h\. ?g\. wells", r"jules verne", r"back to the future",
         r"\be\.t\.", r"stargate", r"battlestar", r"\bfirefly\b", r"the expanse", r"interstellar",
         r"jurassic park", r"starfleet", r"starship", r"mandalorian", r"mass effect", r"\bdaleks?\b",
         r"\bspock\b", r"tardis", r"lightsaber", r"\bjedi\b", r"\bandroids? \b(dream|from)"),
    ),
    "Horror": (
        ("horror", "horror movies", "scary movies", "scary stuff"),
        (r"\bhorror\b", r"stephen king", r"\bzombies?\b", r"vampires?", r"dracula", r"frankenstein",
         r"freddy krueger", r"jason voorhees", r"michael myers", r"the exorcist", r"the shining",
         r"the conjuring", r"pennywise", r"\bchucky\b", r"werewol(f|ves)", r"silent hill",
         r"resident evil", r"leatherface", r"hannibal lecter", r"\bpsycho\b"),
    ),
    "Recent Pop Culture (2020s)": (
        ("recent", "2020s", "pop culture", "current events", "last few years", "recent pop culture",
         "this decade"),
        (),
    ),
}

# Subcategories that roll up into the "Recent Pop Culture (2020s)" topic.
RECENT_SUBCATEGORY_PREFIX = "2020s"
RECENT_TOPIC = "Recent Pop Culture (2020s)"

_COMPILED = {
    name: re.compile("|".join(patterns), re.I) if patterns else None
    for name, (_, patterns) in TOPICS.items()
}

# Bump automatically whenever topics change so existing databases get re-tagged.
TOPICS_VERSION = hashlib.sha1(repr(sorted(TOPICS.items())).encode()).hexdigest()[:12]


def tag(question: str, answer: str, subcategory: str = "") -> set[str]:
    text = f"{question} {answer}"
    topics = {name for name, rx in _COMPILED.items() if rx is not None and rx.search(text)}
    if subcategory:
        if subcategory.startswith(RECENT_SUBCATEGORY_PREFIX):
            topics.add("Recent Pop Culture (2020s)")
        else:
            topics.add(subcategory)
    return topics


def _aliases() -> list[tuple[str, str]]:
    pairs = []
    for name, (aliases, _) in TOPICS.items():
        for alias in (name, *aliases):
            key = normalize(alias)
            if key:
                pairs.append((key, name))
    pairs.sort(key=lambda p: len(p[0]), reverse=True)  # longest phrase first: "dragon ball z" before "dragon ball"
    return pairs


_ALIASES = _aliases()


def find_topic(text: str) -> str | None:
    """Known topic mentioned anywhere in the player's words ("a question about DBZ please")."""
    t = f" {normalize(text)} "
    for key, name in _ALIASES:
        if f" {key} " in t:
            return name
    return None


# Everyday words for whole categories.
CATEGORY_ALIASES = {
    "gaming": "Video Games", "games": "Video Games", "video game": "Video Games", "videogames": "Video Games",
    "movies": "Film & TV", "tv": "Film & TV", "television": "Film & TV", "film": "Film & TV",
    "science": "Science & Tech", "tech": "Science & Tech", "books": "Literature", "sport": "Sports",
    "mythology": "Religion & Mythology", "religion": "Religion & Mythology", "anime": "Anime & Manga",
}
