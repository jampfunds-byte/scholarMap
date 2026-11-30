# Scholar citation map

Takes a Google Scholar page and lists the countries of the institutions of the
authors who cite the work. It also draws a world map with a pin on each country.

## Install

    pip install -r requirements.txt

## Use

    python scholar_citation_map.py "https://scholar.google.com/citations?user=XXXXXXXX"

Supported inputs (URL or a saved `.html` file):

| Scholar page | What is analysed |
|---|---|
| Author profile (`citations?user=…`) | Every paper on the profile and all works citing them |
| Article page (`view_op=view_citation…`) | That paper and all works citing it |
| "Cited by" list (`scholar?cites=…`) | The citing papers shown on the page (10 per page; pass several saved pages) |

Outputs: `citing_countries.csv` (country, code, number of citing works,
institutions), the same list in the terminal, and `citing_countries.png` (the map).

Options: `-o PREFIX` sets the output names, `--max-papers N`, `--max-citations N`
(per paper, for very highly cited work), `--email you@x.org` (OpenAlex's faster
"polite pool"), `--api-key`, `--title`.

### If Google Scholar blocks the download
Scholar often answers scripts with a CAPTCHA. Open the page in your browser, use
*File → Save Page As… (HTML only)*, and pass the saved file instead of the URL.

## How it works
Google Scholar has no API and doesn't show affiliations. So the program reads
only the paper titles from the Scholar page, then looks each paper up in
[OpenAlex](https://openalex.org). OpenAlex is free and records the institution and
country of every author on each citing work. Countries are counted once per citing
work, and a work citing several of the papers counts once. Pins sit at each
country's centre (Natural Earth label point).

Limits: OpenAlex citation counts are close to Scholar's but usually somewhat
lower, because Scholar also counts theses, preprints and other grey literature.
A title that doesn't match any OpenAlex record closely enough (85% similarity)
is skipped and reported.
