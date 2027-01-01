# FS25 ModHub Crossplay RSS Feed

[![Build RSS Feed](https://github.com/ForlornWongraven/RSS-feed-generator/actions/workflows/rss.yml/badge.svg?branch=main)](https://github.com/ForlornWongraven/RSS-feed-generator/actions/workflows/rss.yml)
[![Last Success](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/ForlornWongraven/RSS-feed-generator/main/data/status.json)](https://github.com/ForlornWongraven/RSS-feed-generator/actions/workflows/rss.yml)

Automatisch generierter RSS-2.0-Feed für neue Mods und Updates im **FS25 ModHub Crossplay** – gebaut und veröffentlicht über GitHub Actions.

## Feed-URL

- **RSS-Feed:** `https://ForlornWongraven.github.io/RSS-feed-generator/docs/feed.xml` (bzw. `docs/feed.xml` im Repository)

## Funktionsweise

- **Zeitfenster:** Werktags von **15:00 bis 19:00 Uhr (`Europe/Berlin`)**, inklusive Sommer-/Winterzeit-Berücksichtigung über Cron-Regeln und einem vorgeschalteten Gate-Step in `.github/workflows/rss.yml`.
- **Scraping & Parser:** Liest `mods.php` (Crossplay-Filter) mit Browser- und `Referer`-Headern aus, erkennt Detail-Links über `mod.php?mod_id=...` (mit Fallback auf `mod_detail.php`) und lädt für neue bzw. geänderte Einträge gecacht die Autoreninformationen nach.
- **Feed-Format:** Generiert `docs/feed.xml` mit `[Neu]`- / `[Update]`-Präfix, Vorschaubild in `<description>` und – sofern vorhanden – dem Autor als `<dc:creator>`.
- **Validierung & Status:** Prüft `docs/feed.xml` auf gültiges RSS-XML (inkl. nicht-blockierender `<dc:creator>`-Warnungen) und schreibt nach erfolgreichen Läufen den Zeitstempel in `data/status.json`.

## Projektstruktur

- `.github/workflows/rss.yml` – Workflow mit Gate-Step, Build, Validierung, Status-Update und Auto-Commit
- `scripts/build_feed.py` – Scraper, State-Abgleich, Autor-Lookup und RSS-Generator
- `data/state.json` – Persistierter Stand bereits gesehener Mods und Signaturen
- `data/status.json` – JSON-Endpoint für den `Last Success`-Badge in Shields.io
- `docs/feed.xml` – Ausgegebener RSS-Feed

## Manuelle Ausführung & lokale Tests

Manueller Lauf über **Actions → Build RSS Feed → Run workflow** (`workflow_dispatch` umgeht das Zeitfenster).

Lokaler Testlauf ohne Zeitfenster-Begrenzung:

```bash
IGNORE_TIME_WINDOW=1 MAX_PAGES=2 python3 scripts/build_feed.py
