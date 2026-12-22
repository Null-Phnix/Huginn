"""The words of a question that are worth searching for, and the field it is in."""

import json
from pathlib import Path

import pytest

from huginn import official
from huginn.question import (
    Kind,
    is_about,
    is_named_in,
    kind_of,
    language_of,
    names_apart,
    names_in,
    names_to_look_up,
    search_words,
    stem,
)
from tests.test_official import NOTHING_FOUND

REPLIES = json.loads((Path(__file__).parent / "data" / "wikipedia_search.json").read_text())["replies"]

# Pages that hold the answer. One of them has to be among the first two, because evidence
# reads no more than two pages of one site, and one more for each of several names.
RIGHT_PAGES = {
    "When was the James Webb Space Telescope launched?": ["James Webb Space Telescope"],
    "On what date did Apollo 11 land on the Moon?": ["Apollo 11"],
    "In what year did the Hubble Space Telescope launch?": ["Hubble Space Telescope"],
    "What is the half-life of carbon-14?": ["Carbon-14"],
    "How tall is Mount Everest?": ["Mount Everest"],
    "What is the speed of light in a vacuum?": ["Speed of light"],
    "On what date did the Berlin Wall fall?": ["Fall of the Berlin Wall"],
    "Which is larger by total area, Canada or the United States?": ["List of countries and dependencies by area"],
    "Which river is longer, the Nile or the Amazon?": ["List of river systems by length"],
    "How many moons does Saturn have?": ["Moons of Saturn"],
    "On what date did the Titanic sink?": ["Sinking of the Titanic"],
    "On what date did the first iPhone go on sale?": ["IPhone (1st generation)"],
    "Who wrote the novel Frankenstein?": ["Frankenstein"],
    "What is the capital city of Australia?": ["List of Australian capital cities"],
    "How deep is the Mariana Trench at its deepest point?": ["Mariana Trench", "Challenger Deep"],
    "How old is the universe?": ["Age of the universe"],
    "How far is the Moon from Earth?": ["Lunar distance"],
    "Who painted the Mona Lisa?": ["Mona Lisa"],
    "When did World War II end?": ["End of World War II in Europe"],
    "How many people live in Tokyo?": ["Tokyo"],
    "What is the boiling point of ethanol?": ["Ethanol"],
    "Who discovered penicillin?": ["Discovery of penicillin"],
    "What is the largest desert in the world?": ["List of deserts"],
    "Which country won the 2018 FIFA World Cup?": ["2018 FIFA World Cup"],
    "What is the chemical symbol for gold?": ["Gold"],
    "When did The Beatles break up?": ["Break-up of the Beatles"],
    "What language is spoken in Brazil?": ["Languages of Brazil"],
    "Does creatine improve memory?": ["Creatine"],
}


@pytest.mark.parametrize("question", RIGHT_PAGES)
async def test_right_page_is_among_those_that_are_read(api, question):
    api.update(NOTHING_FOUND)
    found = REPLIES[" ".join(search_words(question))]
    api["wikipedia"] = {"pages": [{**page, "key": page["title"].replace(" ", "_")} for page in found]}
    answer = await official.search(question)
    read = [hit.title for hit in answer.hits[:2 + len(answer.names)]]
    assert set(read) & set(RIGHT_PAGES[question])


class TestWords:
    @pytest.mark.parametrize(
        ("question", "words"),
        [
            ("How many years did it take to go?", "years"),
            ("When was the Eiffel Tower built?", "Eiffel Tower"),
            ("When was it built?", "built"),
            ("How does photosynthesis work?", "photosynthesis"),
            ("What is the name of the highest mountain on Earth?", "highest mountain"),
            ("How do I reverse a list in Go?", "reverse list Go"),
            ("Who are The Who?", "Who"),
            ("Why did the US leave?", "US leave"),
            ('Who said "to be or not to be"?', "said to be or not to be"),
            ("WHAT IS THE CAPITAL OF PERU", "CAPITAL PERU"),
            ("What is a leap year?", "leap year"),
            ("What was the date of the Battle of Hastings?", "Battle Hastings"),
            ("Who wrote The Day of the Jackal?", "wrote Day Jackal"),
            ("What is C++?", "C++"),
            ("On what day did World War I start?", "World War I start"),
            ("When can I visit Napoleon?", "visit Napoleon"),
            ("How much does a blue whale weigh?", "blue whale"),
            ("What does DNA stand for?", "DNA"),
            ("what is it", ""),
        ],
    )
    def test_words_that_are_sent(self, question, words):
        assert " ".join(search_words(question)) == words

    @pytest.mark.parametrize(
        "forms",
        ["sink sinks sinking sank sunk", "launch launches launched launching", "discover discovered discovery",
         "run running runs", "city cities", "invent invented invention", "large larger largest", "fall fell falling fallen", "sell sold sale sales"],
    )
    def test_forms_of_a_word_are_one(self, forms):
        assert len({stem(form) for form in forms.split()}) == 1

    @pytest.mark.parametrize("words", ["gas glass", "king kin", "bus bu", "species special", "red re"])
    def test_other_words_stay_apart(self, words):
        assert len({stem(word) for word in words.split()}) == 2

    def test_names_and_numbers(self):
        assert names_in("How tall was Napoleon in 1804 compared with others?") == ["Napoleon", "1804"]
        assert names_in("Did vitamin B help Napoleon?") == ["Napoleon"]


class TestLanguage:
    @pytest.mark.parametrize(
        ("question", "language", "words"),
        [
            ("In welchem Jahr wurde der Kölner Dom fertiggestellt?", "de", "Kölner Dom"),
            ("Was ist Photosynthese?", "de", "Photosynthese"),
            ("En quelle année la tour Eiffel a-t-elle été construite ?", "fr", "tour Eiffel"),
            ("¿En qué año murió Cervantes?", "es", "Cervantes"),
            ("Quando è nato Leonardo da Vinci?", "it", "Leonardo Vinci"),
            ("Quando nasceu Camões?", "pt", "Camões"),
            ("Hoe hoog is de Domtoren in Utrecht?", "nl", "Domtoren Utrecht"),
            ("Who wrote Cien años de soledad?", "en", "wrote Cien años de soledad"),
            ("tour de france winner", "en", "tour de france winner"),
            ("population of rio de janeiro", "en", "population rio de janeiro"),
            ("How long do die attach processes take?", "en", "attach processes"),
            ("1984", "en", "1984"),
        ],
    )
    def test_language_and_the_words_that_are_left(self, question, language, words):
        assert (language_of(question), " ".join(search_words(question))) == (language, words)


class TestNames:
    @pytest.mark.parametrize(
        ("question", "names"),
        [
            ("Who was born first, Marie Curie or Albert Einstein?", ["Marie Curie", "Albert Einstein"]),
            ("When was the Bank of England founded?", ["Bank of England"]),
            ("Was World War I longer than World War II?", ["World War I", "World War II"]),
            ("How does asyncio.TaskGroup work in Python?", ["asyncio.TaskGroup in Python"]),
            ("What happened in 1989?", []),
            ("WHAT IS THE CAPITAL OF PERU", []),
            ("how many bones does an adult have", []),
        ],
    )
    def test_things_a_question_names(self, question, names):
        assert names_apart(question) == names

    def test_german_nouns_are_not_looked_up_one_by_one(self):
        assert names_to_look_up("Welche Stadt hat mehr Einwohner, Köln oder Bonn?") == []
        both = ["Marie Curie", "Albert Einstein"]
        assert names_to_look_up("Wer wurde zuerst geboren, Marie Curie oder Albert Einstein?") == both

    @pytest.mark.parametrize(
        ("names", "text", "named"),
        [
            (["Kölner Dom"], "Wolf Schneider was a journalist", False),
            (["Kölner Dom"], "Die Türme des Doms", True),
            (["Marie Curie", "Albert Einstein"], "Einstein was born in Ulm", True),
            (["Erdogan"], "Recep Tayyip Erdoğan", True),
            (["Apollo 11"], "Chapter 11", False),
            (["US"], "The United States has 50 states", True),
            ([], "anything", True),
        ],
    )
    def test_page_has_to_hold_one_of_the_names(self, names, text, named):
        assert is_named_in(names, text) is named


class TestKind:
    @pytest.mark.parametrize(
        ("question", "kind"),
        [
            ("How do I limit a service's memory with MemoryMax?", Kind.PROGRAMMING),
            ("reverse a list in python", Kind.PROGRAMMING),
            ("What does os.path.join() do?", Kind.PROGRAMMING),
            ("What is a mutex in C++?", Kind.PROGRAMMING),
            ("When should I use git rebase?", Kind.PROGRAMMING),
            ("When was Linux released?", Kind.GENERAL),
            ("What is the longest python ever found?", Kind.GENERAL),
            ("How do I clean rust off iron?", Kind.GENERAL),
            ("How tall is Mount Everest?", Kind.GENERAL),
            ("Can ibuprofen raise blood pressure?", Kind.MEDICAL),
            ("What is the treatment for bronchitis?", Kind.MEDICAL),
            ("What is the function of memory B cells?", Kind.GENERAL),
            ("Who discovered insulin?", Kind.GENERAL),
            ("How many bones are in the human body?", Kind.GENERAL),
            ("What is the longest bone in the human body?", Kind.GENERAL),
            ("What does DNA stand for?", Kind.GENERAL),
            ("Why does my React component render twice?", Kind.PROGRAMMING),
        ],
    )
    def test_field_of_a_question(self, question, kind):
        assert kind_of(question) == kind


class TestFit:
    def test_same_event_of_another_year_does_not_fit(self):
        words = search_words("Who won the 2018 World Cup?")
        assert is_about(words, "2018 World Cup", "")
        assert not is_about(words, "2027 World Cup", "")

    def test_page_with_every_word_fits_whatever_its_title(self):
        assert is_about(["first", "woman", "Nobel"], "Marie Curie", "She was the first woman to win a Nobel Prize")
        assert not is_about(["boiling", "point", "ethanol"], "Azeotrope", "a mixture with a boiling point")

    def test_title_made_of_the_words_of_the_question_fits(self):
        assert is_about(["creatine", "improve", "memory"], "Creatine", "")
        assert not is_about(["creatine", "improve", "memory"], "Creatine kinase", "")


class TestSources:
    @staticmethod
    def _asked(api):
        def name(url, params):
            return params.get("site") or ("pubmed" if "esearch" in url else "wikipedia")

        return [name(url, params) for url, params in api["asked"]]

    @pytest.mark.parametrize(
        ("question", "sources"),
        [
            ("How tall is Mount Everest?", ["wikipedia"]),
            ("How do I sort a list in python?", ["stackoverflow", "unix", "wikipedia"]),
            ("How do I limit memory with systemd?", ["unix", "stackoverflow", "wikipedia"]),
            ("What is asthma?", ["wikipedia", "pubmed"]),
            ("Does aspirin prevent cancer?", ["pubmed", "wikipedia"]),
        ],
    )
    async def test_only_sources_of_the_field_are_asked_best_first(self, api, question, sources):
        api.update(NOTHING_FOUND)
        await official.search(question)
        assert self._asked(api) == sources

    async def test_sources_take_turns(self, api):
        api["esearch"] = {"esearchresult": {"idlist": ["1", "2"], "count": "2"}}
        api["esummary"] = {"result": {n: {"title": f"Aspirin and cancer {n}"} for n in "12"}}
        api["wikipedia"] = {"pages": [
            {"key": f"Aspirin_{n}", "title": f"Aspirin and cancer {n}", "excerpt": "", "description": None} for n in "12"
        ]}
        hits = (await official.search("Does aspirin prevent cancer?")).hits
        assert [hit.url.split("/")[2][:2] for hit in hits] == ["pu", "en", "pu", "en"]

    async def test_names_alone_are_tried_when_no_page_holds_every_word(self, api):
        api.update(NOTHING_FOUND)
        await official.search("How tall was Napoleon compared with others?")
        assert [params["q"] for _, params in api["asked"]] == ["Napoleon compared others", "Napoleon"]

    async def test_name_of_a_language_alone_is_not_searched(self, api):
        api.update(NOTHING_FOUND)
        await official.search("How do I reverse a list in Go?")
        assert self._asked(api).count("wikipedia") == 1

    async def test_page_that_lists_meanings_is_left_out(self, api):
        api["wikipedia"] = {"pages": [
            {"key": "Gold_(x)", "title": "Gold", "excerpt": "", "description": "Topics referred to by the same term"}
        ]}
        assert (await official.search("gold")).hits == []
