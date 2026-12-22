# Pages for the passage check

Real pages as Huginn's markdown, cut down on 2026-12-22: long sections, long reference lists and
one map row of 15,000 characters are shorter or gone. `questions.tsv` holds questions with the
answer as a pattern, and whether the passages held it at 2,500, 5,000 and 8,000 characters:
`before` the change of that day (commit `a814876`), and after it for `/v1/scrape` with a query
(`scrape`) and for `/v1/evidence` (`evidence`, link text only). The pattern is matched on the text
without link addresses. `tests/test_passage_pages.py` reads both.

Relative links in the pages from outside Wikipedia point at a wrong host. Nothing reads them.

| Pages | Source | Licence |
|---|---|---|
| fall_of_the_berlin_wall, golden_gate_bridge, krakatoa, lake_baikal, list_of_largest_cities, mount_everest, penicillin, rust, titanic | en.wikipedia.org | CC BY-SA 4.0 |
| de_zugspitze | de.wikipedia.org | CC BY-SA 4.0 |
| mdn_fetch | developer.mozilla.org, Mozilla contributors | CC BY-SA 2.5 |
| archwiki_ssd | wiki.archlinux.org | GFDL 1.3 or later |
| govuk_minwage | www.gov.uk | Open Government Licence 3.0 |
| plos | journals.plos.org, 10.1371/journal.pone.0000308, Piwowar and others | CC BY |
| postgres | www.postgresql.org documentation | PostgreSQL licence |
| irs_p1635 (a PDF), nasa_mars, usgs | US government | public domain |
| so_delete_remote_branch | stackoverflow.com/questions/2003505, through its API: the question and its 5 best answers | CC BY-SA 4.0, and older versions for older answers |
| pep8 | peps.python.org | public domain |
| wikinews | en.wikinews.org, 2005 | public domain |
