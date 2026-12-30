# Scholar citation map

Takes a Google Scholar page and lists the countries and cities of the institutions
of the authors who cite the work. It also draws a world map with a pin on each city:
institutions in different cities of the same country each get their own pin, and
institutions in the same city share one.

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

Outputs go in the `output` folder next to the program (created if needed):
- `citing_countries.csv`: country, code, number of citing works, institutions
- `citing_countries_cities.csv`: city, country, coordinates, number of citing works, institutions
- `citing_countries.png`: the map, with a red pin on each city and, along the bottom,
  the number of citing institutions and countries
- both lists are also printed in the terminal

A few authors are listed in OpenAlex with a country but no institution, and a few
institutions have no location. Countries known only that way get a grey pin at the
country's centre, so they still appear on the map. The map has no title or legend.

Options: `-o PREFIX` sets the output names, `--max-papers N`, `--max-citations N`
(per paper, for very highly cited work), `--email you@x.org` (OpenAlex's faster
"polite pool"), `--api-key`, `--out-dir FOLDER` (save somewhere other than `output`), `--pin-size N` (default 15; smaller helps
where many cities are close together).

### If Google Scholar blocks the download
Scholar often answers scripts with a CAPTCHA. Open the page in your browser, use
*File → Save Page As… (HTML only)*, and pass the saved file instead of the URL.

## How it works
Google Scholar has no API and doesn't show affiliations. So the program reads
only the paper titles from the Scholar page, then looks each paper up in
[OpenAlex](https://openalex.org). OpenAlex is free and records the institution and
country of every author on each citing work. Each institution's city and
coordinates also come from OpenAlex (looked up 50 at a time and cached on disk,
so later runs are faster). Institutions with the same city name in the same country
share one pin, placed at the average of their coordinates; Cambridge, US and
Cambridge, UK stay separate. Countries and cities are counted once per citing work,
and a work citing several of the papers counts once.

Limits: OpenAlex citation counts are close to Scholar's but usually somewhat
lower, because Scholar also counts theses, preprints and other grey literature.
A title that doesn't match any OpenAlex record closely enough (85% similarity)
is skipped and reported.
