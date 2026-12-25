# Analysis

The Quarto documents in this directory describe the corpus, the annotation data, the citation graph, and the three combined. Three toolsets run outside the render because they take hours or days, need a GPU, or call an outside service and write files. `gn_analysis/` runs Girvan-Newman community detection and has a language model name the resulting clusters. Its finished outputs stay in its results folder, and 02 and 03 read each run from `analysis/gn_analysis/results/<run>/`. `region_matching/` matches the Region field of the annotation to Wikidata places and writes `region_lookup.csv` beside its script, which 01 reads. Its README defines the region terms used in 01.

## Documents

| File | Content | Reads | Writes |
|---|---|---|---|
| `index.qmd` | Shell that includes 00 to 03 in order, then a Future work section | the four documents | none |
| `00_overview.qmd` | Part 0, corpus overview | `data/bibliography.json`, `data/annotations.csv`, `data/citation_edgelist.csv`, `data/citation_edgelist_annotated.csv`, `CitationAnalysis/corrections.yaml` | none |
| `01_annotation.qmd` | Part 1, annotation descriptives | `data/references.csv`, `analysis/region_matching/region_lookup.csv`, and the definitions in `analysis/region_matching/match_regions.R` | `analysis/bibvik_annotation_df.csv` (untracked) |
| `02_network_structure.qmd` | Part 2, structure of the citation graph | `data/bibliography.json`, `data/citation_edgelist_annotated.csv`, `data/citation_edgelist_annotated_no_seed.csv`, `analysis/gn_analysis/results/<run>/` | `analysis/bibvik_node_table.csv` (untracked); `cluster_groups.csv` in the seed-filtered run's `labels/` folder; the full-size cluster map as a PDF |
| `03_joined_descriptions.qmd` | Part 3, structure joined to annotation | `analysis/bibvik_annotation_df.csv`, `analysis/bibvik_node_table.csv` | none |
| `open-scholarly-metadata.qmd` | Scratch notes on retrieving references from OpenCitations and Crossref | n/a | n/a |

`index.qmd` renders 00 to 03 in that order. 03 reads files that 01 and 02 write, so a single document rendered on its own needs 01 and 02 rendered first. `open-scholarly-metadata.qmd` is not part of the render.

## Where outputs live

Documents read committed files, so a render never needs a pipeline run. The exported bibliography and edge lists reach `data/` by a copy step, in the commits titled "Sync exported data files". Girvan-Newman runs and the region lookup are committed where they are written, the way the earlier single run was.

| Output | Produced by | Working location | Read from |
|---|---|---|---|
| Bibliography, edge lists, graph exports | the BibVik pipeline in `CitationAnalysis/` | `BibVik_output/` on the server | `data/` |
| Region lookup | `region_matching/match_regions.R`, stages `match` and `nesting` | `analysis/region_matching/`, with `region_lookup_needs_review.csv` beside it | the same folder |
| Girvan-Newman runs and their labels | `gn_analysis/detect_and_label_clusters.py` | `analysis/gn_analysis/results/<run>/`, labels in `<run>/labels/` | the same folder |

## Girvan-Newman and cluster labelling

`gn_analysis/detect_and_label_clusters.py` runs Girvan-Newman on the with-seed and the no-seed graph, cuts each run at the working partition, has a language model label the clusters and name the groups that 02 forms from them, and places every work for the cluster map with ForceAtlas2. Groups come after a first render of 02, which writes `cluster_groups.csv`; the program then names them, and a second render shows the names. `gn_analysis/README.md` describes the program, its steps, its outputs and how to run it.

### Committing finished runs

02 and 03 read each run from `analysis/gn_analysis/results/<run>/`. Run this on the server when the log ends with `all steps finished`.

```bash
cd ~/models/BibVik
git pull
git add analysis/gn_analysis/results/*/communities.csv analysis/gn_analysis/results/*/final_edgelist.csv analysis/gn_analysis/results/*/modularity_trace.csv analysis/gn_analysis/results/*/removal_log.csv analysis/gn_analysis/results/*/cut.csv analysis/gn_analysis/results/*/labels/representatives.csv analysis/gn_analysis/results/*/labels/cluster_labels_unresolved.csv analysis/gn_analysis/results/*/labels/cluster_labels.csv analysis/gn_analysis/results/*/labels/duplicate_resolution.csv analysis/gn_analysis/results/*/labels/group_labels.csv analysis/gn_analysis/results/*/labels/group_resolution.csv analysis/gn_analysis/results/*/layout.csv
git commit -m "Add the finished Girvan-Newman runs and their labels"
git push
```

Then pull on the machine that renders and render 02 and 03, or `index.qmd`. 02 reads the round from `cut.csv`, so it needs no round number. For each graph it builds the dendrogram image and the two subcluster files when they are missing or older than the cut file. `.gitignore` excludes every `*.png` and the subcluster files, so none is committed, and all are built on the first render.

If the runs are later copied into `data/` instead, change `gn_root` in the `gn-paths` chunk of 02 to `here("data", "gn")` and nothing else.

## Not yet done

Each item appears once here. The documents no longer carry their own lists.

### Region (01, 03)

- Cross-tab region against gender. Region is cross-tabbed against topic, method and source.

### Planned comparisons (03)

- Test whether centrality (`in_degree`, `betweenness`, `pagerank`) within a cluster correlates with author gender, that is, whether the most central or bridging works in a cluster are disproportionately authored by one gender even when the cluster's dominant topic is not gender-skewed.
- Analyze self-citation by gender, cluster and unique individual, and test whether the rate tracks centrality or prevalence across clusters. Test whether women-led work is cited more in some clusters than others, using average out-degree within each cluster filtered by the recipient's author information and divided further by the sender's gender.
- Build per-F2-node citer profiles. For F2 works with `in_degree` above a threshold, characterize the gender, topic and method of their F1 citer set and whether the set is structurally clustered or scattered. This shows whether a source works as a shared touchstone across the field's divisions or as an in-group marker.

### Pipeline and data

- Patch `_find_duplicate()` and `_merge_into()` in the pipeline. Do not run `--extract` or `--iterate-f1` until then.
- Resolve the 59 field corrections that no online source can settle, and split the `bradley2002` title, which glues two references together.


### Parked

Decided to leave this until the data fixes can be batched.

- Fix the shared-PDF problem, then rerun Girvan-Newman. Fourteen pairs of annotated papers have reference lists that are at least 50% identical. Eight are on a shared PDF: harrison2016 with anchukaitis2017, hayeursmith2013 with hartman2017, graslund2012a with pilo2018, hedeager2003 with hedeager2010, gardela2014 with croix2016, feveile2015 with feveile2017, kalmring2016 with price2018b and pentz2009 with christensen2013. Six were found by comparing all reference lists: price2005 with gardela2008, kitzlerahfeldt2013 with wicker2013, ashby2015a with ashby2015, aannestad2018a with aannestad2018, barrett2010 with barrett2008 and glorstad2012 with andren2006b. The coders annotated both papers of each pair separately, and the annotations match on 14% to 54% of codes, so one paper in each pair carries the other's reference list and its own list is missing. croix2015 and croix2016 are one work under two keys. Eight more records on a shared PDF have reference lists that differ by more than half from their partner's and need a look at the PDFs first. `corrections.yaml` has no action that clears only a record's outgoing citations, and `delete` would also remove works that other papers cite, so the fix needs a new action. The cause probably sits in `_find_duplicate()`. Any change to the edge list needs new Girvan-Newman runs on both graphs, new labels and a re-render, so batch this with the other data fixes.

## Related documents

- `gn_analysis/README.md` describes `detect_and_label_clusters.py`: Girvan-Newman, the cut, representative selection, labelling, the duplicate-label check, group names and the layout.