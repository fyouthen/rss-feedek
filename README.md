# rssgen – RSS feed gyár

`linkek.md` → automatikusan generált, **veszteségmentes RSS 2.0 feedek** bármilyen RSS-olvasóhoz.
Nem kell kézzel feedeket építeni: a program minden linkről eldönti, hogy van-e natív RSS/Atom feedje
(azt használja), vagy a listaoldalból és a cikkoldalakból nyeri ki a tartalmat.

## Élesben (GitHub Pages)

- **Telefonos beállító oldal:** https://fyouthen.github.io/rss-feedek/telefon.html
- **OPML – mind a 119 feed:** https://fyouthen.github.io/rss-feedek/opml.xml
- **Egyetlen összesítő feed:** https://fyouthen.github.io/rss-feedek/all.xml
- **Egyedi feed:** https://fyouthen.github.io/rss-feedek/feeds/<source-id>.xml
- **Forrás repó:** https://github.com/fyouthen/rss-feedek

A `.github/workflows/pages.yml` 15 percenként (és minden `main` push-nál) futtatja a generálást,
az állapotot (`data/rss.db`) a `state` ágra menti, a `public/` mappát pedig GitHub Pages-re teszi ki.
A legfrissebb generált oldal: https://fyouthen.github.io/rss-feedek/index.html

## Mit tud?

- **Hibrid feltárás (Doctor):**
  - natív feed (`<link rel="alternate">`, szekció-specifikus feed-próba, root feed csak gyökér oldalnál),
  - JSON-LD / OpenGraph / meta adatok a cikkoldalakról,
  - listaoldal-heurisztika (ismétlődő linkminta) + opcionális kézi CSS-szelektorok.
- **Veszteségmentes RSS 2.0 kimenet:**
  - `<content:encoded>` teljes cikk-HTML (CDATA),
  - `<media:content>` / `<enclosure>` képek (abszolutizált URL-ek, lazy-load `data-src` kezelés),
  - `<dc:creator>`, `<pubDate>`, `<dc:date>`, `<atom:updated>`,
  - `<category>` címkék/kategóriák, stabil `<guid>`, `<description>` összefoglaló.
- **Kategória-szűrés lista módban:** ha a forrás egy kategória/tag oldal, csak azok a cikkek kerülnek be,
  amelyek oldala visszalinkel a kategóriára (a `membership_check` kikapcsolható, illetve generikus
  listaoldalaknál – `/cikkek`, `/toplistak` – automatikusan kimarad).
- **Adaptív frissítés:** alap 30 perc, üres/hibás futások után növekvő várakozás, `--due-only` / `--loop` mód.
- **Per-source felülírások** YAML-ban (`list_selector`, `article_selector`, `date_selector`,
  `author_selector`, `feed_url`, `refresh_minutes`, `max_items`, …) – a `doctor`/`init` sosem írja felül őket.
- **Statikus kimenet:** `public/feeds/<id>.xml`, `public/opml.xml` (és `rss-feedek.opml`),
  `public/rss-feedek-flat.opml` (csoportok nélküli OPML), `public/all.xml` (mindent egyben),
  `public/telefon.html` (telefonos beállítás), `public/status.json`, `public/status.html`,
  `public/index.html` – bármilyen statikus tárhelyről kiszolgálható.
- **Kombinált feed:** `all.xml` a 119 forrásból a legfrissebb cikkeket adja egyetlen feedben (forrás szerint
  címkézve, link szerinti duplikációk nélkül) – olyan olvasókhoz, amelyek egy URL beillesztésével indulnak.
- **SQLite állapot** (`data/rss.db`): itemek, ETag/Last-Modified, hibák, következő futás, kiszűrt linkek.
- **Nyers HTML archívum** (gz, 30 nap): hibakereséshez / szelektor finomításhoz.

## Gyors indítás

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"

# 1) linkek.md -> sources/*.yaml
.venv/bin/python -m app init --links linkek.md

# 2) feltérképezés (natív feed / listaoldal-minta)
.venv/bin/python -m app doctor --concurrency 8 --host-interval 0.7

# 3) első futás (minden forrás, max 12 új item / forrás)
.venv/bin/python -m app run --max-new 12 --concurrency 8 --host-interval 0.7

# 4) helyi megtekintés
.venv/bin/python -m app serve --port 8000
# http://127.0.0.1:8000/index.html  |  /opml.xml  |  /feeds/<id>.xml
```

Telepítés után a `rssgen` console script is használható (`.venv/bin/rssgen …`), a példákban
`.venv/bin/python -m app` áll.

## Parancsok

| Parancs | Leírás |
|---|---|
| `init [--links linkek.md] [--prune]` | `linkek.md` feldolgozása → `sources/<slug>.yaml`. Meglévő fájlokat nem ír felül; `--prune` törli a linkekből eltűnt forrásokat. |
| `doctor [--only minta...]` | Minden forrás feltérképezése, `feed_url` auto-kitöltése, `reports/doctor.md` + `doctor.json`. |
| `run [--only minta...] [--max-new N] [--due-only] [--loop]` | Források feldolgozása és a feedek + OPML + státusz generálása. |
| `render` | Csak a kimenet újragenerálása a DB-ből (hálózat nélkül). |
| `reextract [--only minta...]` | Minden tárolt item újraletöltése és újrakinyerése a cikkoldalról (tartalmi javítások után); a nem cikkoldalnak bizonyuló itemek törlése és kiszűrt linkként jelölése. |
| `status` | Táblázatos állapot: mód, utolsó státusz, item szám, utolsó siker, hiba. |
| `serve [--port 8000] [--host 127.0.0.1]` | A `public/` statikus kiszolgálása; `--host 0.0.0.0` a helyi hálózatról is elérhetővé teszi. |

Közös opciók: `--root DIR` (projekt gyökér, alap: aktuális mappa), `--base-url URL`
(a feedek publikus URL-jei alá; alap `http://localhost:8000/feeds`, vagy `RSSGEN_BASE_URL` env).
`run`/`doctor` opciók: `--concurrency`, `--host-interval`, `--no-robots`, `--quiet`.

### Ütemezés / démon

A felhőben ezt a `.github/workflows/pages.yml` végzi (15 percenkénti cron, állapot a `state` ágon,
deploy GitHub Pages-re). Helyi futtatásnál:

```bash
# csak az esedékes források futtatása (cron-ból, pl. 10 percenként):
RSSGEN_BASE_URL=https://<host>/feeds .venv/bin/python -m app run --due-only --quiet

# vagy folyamatos módban:
RSSGEN_BASE_URL=https://<host>/feeds .venv/bin/python -m app run --loop --poll 60
```

A globális opciók (`--root`, `--base-url`) a parancs elé kerülnek, pl.
`.venv/bin/python -m app --base-url https://<host>/feeds render`; alternatíva a `RSSGEN_BASE_URL` env változó.

A `--only` slugra és címre is illeszkedő shell-minta (pl. `--only 'diningguide*' 'jelenkor*'`),
de a globális OPML/státusz ilyenkor is minden forrásra újragenerálódik.

## Hogyan dől el egy forrás módja?

- `mode: auto` (alap): ha van `feed_url` → **rss**, különben **list**.
- `mode: rss` / `mode: list`: kikényszeríti az adott stratégiát.
- `doctor` csak akkor tölti ki automatikusan a `feed_url`-t, ha az oldal deklarált, a szekcióhoz
  tartozó feedet ad meg (a site-wide gyökér feedeket kategóriaoldalaknál elutasítja), vagy ha
  szekció-szintű feed-próba sikeres. Lista módban a cikkoldalakat a listaoldal mintájából nyeri ki,
  majd a `membership_check` alapján szűri. Ha a listaoldal JS-ből tölti a cikkeket (pl. WordPress
  REST API vagy sitemap), a `list_api_url` adható meg: ilyenkor a lista mód a JSON/XML végpontból
  veszi a linkeket (több URL szóközzel elválasztva is megadható; sitemapnál a `lastmod` szerint
  csökkenő sorrendben, a forrás szekciójára szűrve).
  A lista mód a statikus oldalakat (tanácsadó központ, GYIK, impresszum, kategórialista stb.)
  `is_article_page` ellenőrzéssel kiszűri, és a kiszűrt linkeket `skipped_links`-ként tárolja.

### Forrás YAML példa

```yaml
id: qubit-pszichologia
url: https://qubit.hu/tag/pszichologia
title: qubit – pszichológia
group: qubit
enabled: true
language: hu
mode: auto              # auto | rss | list
feed_url: null          # natív feed URL (doctor írja be, vagy kézzel)
refresh_minutes: 30
max_items: 60
max_new_items: 12
render: false
list_selector: null     # pl. "main .article-list a"
list_api_url: null      # pl. WordPress REST API JSON lista végpont
article_selector: null  # pl. "article .entry-content"
date_selector: null     # pl. ".datum"
author_selector: null   # pl. ".byline a"
membership_check: true  # lista módban kategória-hozzátartozás ellenőrzése
notes: null
```

Ha egy listaoldalon a heurisztika nem talál legalább 3 ismétlődő linkmintát, a Doctor jelzi, és
kézi `list_selector` kell. A `run` naplója `! ` jelöléssel mutatja a kiszűrt jelölteket, a feed
hiba + lista fallback esetét, illetve a kikapcsolt hozzáférés-ellenőrzést.

## RSS olvasóba importálás

- **OPML:** `https://fyouthen.github.io/rss-feedek/rss-feedek.opml` (ugyanaz, mint az `opml.xml`)
  → importáld az olvasóba (ha az app OPML URL-t támogat) vagy mentsd le fájlként. A csoportok
  megőrződnek; a csoport nélküli források a domain-márkájuk szerinti csoportba kerülnek.
  Ha egy olvasó nem kezeli a csoportokat, használd a lapos változatot:
  `https://fyouthen.github.io/rss-feedek/rss-feedek-flat.opml`.
- **Egyetlen feed (egy URL beillesztése):** `https://fyouthen.github.io/rss-feedek/all.xml`.
- **Egyedi feed:** `https://fyouthen.github.io/rss-feedek/feeds/<source-id>.xml`.
- **Telefonos segédoldal:** `https://fyouthen.github.io/rss-feedek/telefon.html` (másolás gombokkal).
- A feedekben lévő linkek a `--base-url` alapján épülnek fel, ezért más domainen
  `--base-url https://<host>/feeds` (vagy `RSSGEN_BASE_URL`) szükséges a `run`/`render` előtt.
- **NetNewsWire:** `File → Import Subscriptions…` az OPML fájllal (119 külön feed jelenik meg,
  csoportokkal); ne az `all.xml`-t importáld, ha külön feedeket szeretnél.
- **CommaFeed / feeeed:** az OPML-t az „Import OPML” funkcióval töltsd be (nem az „Add feed”
  mezőbe). Ha a feedek megjelennek, de nem hoznak cikket, a feednézet hibajelzése és a
  „Fetch all my feeds now” gomb segít; a lapos OPML-lel ellenőrizhető, hogy a csoportosítás nem
  okoz-e problémát.

## Közzététel

Éles környezetben a GitHub Pages szolgálja ki a `public/` tartalmát a `.github/workflows/pages.yml`
workflow-val. A `data/rss.db` állapot a `state` ágon él (egyetlen, force-pusholt commit), így a
repó története nem hízik; a `public/` pedig artifactként kerül fel a Pages-re. A `serve` csak helyi
fejlesztéshez való; a `scripts/public_daemon.py` egy opcionális helyi „alagút + frissítő” démon
(Cloudflare quick tunnel), ha GitHub nélkül szeretnéd telefonról elérni.

### Docker

```bash
docker compose run --rm rssgen init
docker compose run --rm rssgen doctor --concurrency 8 --host-interval 0.7
docker compose up -d --build
# feedek: http://localhost:8080/feeds/<id>.xml  |  OPML: http://localhost:8080/opml.xml
```

A `rssgen` konténer `run --loop --poll 60` módban fut, a `web` (nginx) a `public/`-t szolgálja ki.
Éles URL-hez a `compose.yaml`-ban állítsd be a `RSSGEN_BASE_URL` környezeti változót.

## Tesztek

```bash
.venv/bin/python -m pytest
```

A tesztek lefedik a slug/cím képzést, URL-normalizálást, dátumfeldolgozást, YAML regressziót
(felülírások megőrzése), cikk-kinyerést (JSON-LD, magyar szöveges dátum, szerző, képek, tartalom),
listaoldal-heurisztikát, kategória-szűrést, SQLite store-t és a feed/OPML/státusz renderelést.

## Projekt szerkezet

```
linkek.md            a forráslinkek csoportosítva
app/                 Python csomag (cli, registry, doctor, fetch, extract, pipeline, store, render, util)
sources/<id>.yaml    forrásonkénti beállítások (init/doctor generálja, kézi felülírások megmaradnak)
data/rss.db          SQLite állapot és itemek
data/raw/            opcionális nyers HTML archívum (gz, 30 nap)
reports/             doctor.md, doctor.json
public/              generált feedek, opml.xml, all.xml, telefon.html, status.json/html, index.html
scripts/             public_daemon.py (opcionális helyi tunnel+frissítő démon)
.github/workflows/   pages.yml (GitHub Actions: frissítés + state mentés + Pages deploy)
tests/               pytest tesztek
```

## Jelenlegi állapot (2026-12-20, GitHub Pages)

- 119 link a `linkek.md`-ben → 119 source YAML; a GitHub Pages-en mind a 119 feed elérhető
  (`opml.xml`, `feeds/<id>.xml`) és az összesítő `all.xml` (237 cikk, mind a 119 forrás legalább
  egyszer szerepel benne, link szerint deduplikálva).
- Állapot a `state` ágon: 854 item; a GitHub Actions első futása 382 új itemet dolgozott fel.
- Utolsó státusz a Pages-en: 115/119 forrás `ok`, 4 `error`, 0 még-nem-futott. A frissítő workflow
  ettől még sikeresen lefut és közzétesz (a hibás források megőrzik a korábbi cikkeiket).
- Doctor (helyi hálózatról): 119/119 sikeres, 39 natív feed, 79 listaoldal-minta, 0 kézi szelektor.
- Tesztek: 47 passed (`pytest`), a tesztek lefedik a feed/OPML/összesítő/telefon oldal renderelést is.
- Ismert korlátok:
  - GitHub Actions runnerről 4 forrás oldala elérhetetlen/eltérő: `euronews-hu-utazas-destinations`
    és `euronews-hu-utazas-travel-news` (HTTP 406), `kepmas-kultura` (HTTP 403), valamint
    `kavehazak-magazin` (a statikus listaoldalon nincs elég cikklink). Ezek a feedek a Pages-en
    láthatók a korábbi cikkekkel, de amíg a GitHub runnerét blokkolják, nem frissülnek; helyi
    hálózatról a teljes `run` 119/119 forráson hibátlan volt.
  - A GitHub ütemezett workflow-ja 15 percenként indul, de terhelés alatt néhány percet késhet;
    a források saját alap-intervalluma 30 perc (hiba/üresség után növekvő backoff).
  - Az `artmagazin*` oldalak korábban időszakos Cloudflare 403-at adtak, most listából működnek.
  - Néhány oldal (pl. SPA/JS-render) csak nehezebben elemezhető; ilyenkor `article_selector` vagy
    `list_selector` kézi megadása segít.
  - A `robots.txt` tiltását tiszteletben tartjuk (`--no-robots` kikapcsolja).
