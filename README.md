# BibVik

A project whose goal is to identify trends in the published archaeological literature corresponding with shifting attitudes concerning the origins of the Viking Age.

**To preview the site locally:**

1. Download and install [Quarto](https://quarto.org/).
2. Clone this repo and `cd` into it.
3. Use `quarto preview`.
4. Navigate to `localhost:7777` in your web browser.

## Repository

| Folder | Content |
|---|---|
| `CitationAnalysis/` | The BibVik pipeline, which reads the corpus PDFs and builds the bibliography and citation edge lists; see its README and `docs/` |
| `data/` | The exported bibliography, edge lists and annotation that the analysis reads |
| `analysis/` | The analysis documents 00 to 03, and the Girvan-Newman and region-matching toolsets in `gn_analysis/` and `region_matching/`; see `analysis/README.md` |
| `manuscript/` | The manuscript sections |
| `notes/` | Meeting notes |
| `assets/` | The bibliography, citation style, filters and styles shared by the site |

