# Girvan-Newman and cluster labelling

`detect_and_label_clusters.py` holds every step from the Girvan-Newman runs to the final cluster labels, for the with-seed and the no-seed graph. You run it on the server. `02_network_structure.qmd` and `03_joined_descriptions.qmd` read its finished outputs from `results/<run>/`.

## Graphs

| | With seed | No seed |
|---|---|---|
| Edge list | `data/citation_edgelist_annotated.csv` | `analysis/gn_analysis/edgelist_annotated_no_seed.csv` |
| Directed edges | 30,155 | 29,786 |
| Undirected edges in Girvan-Newman | 30,153 | 29,784 |
| Nodes | 18,936 | 18,935 |
| Components at the start | 1 | 1 |
| Run folder | `results/annotated` | `results/annotated_no_seed` |

The no-seed list is the with-seed list minus the seed paper (`lund2021`) and its outgoing edges. Both lists have a `source,target` header. Representative selection draws on the full edge list, `data/citation_edgelist.csv`, and on the titles in `data/bibliography.json`.

## Running it

On the server, inside one tmux session:

```bash
tmux new -s bibvik
cd ~/models/BibVik/CitationAnalysis && source .venv/bin/activate && cd ../analysis/gn_analysis
python detect_and_label_clusters.py --dry-run   # each step for each graph, as run or skip, with the reason
python detect_and_label_clusters.py             # every step that is missing or out of date
```

Detach with `Ctrl+b`, `d`, and attach again with `tmux attach -t bibvik`. `results/detect_and_label_clusters.log` holds every line of output, each with a timestamp and the name of its graph. The venv needs `igraph` and `requests` (`pip install igraph requests`).

| Command | Steps it runs |
|---|---|
| `python detect_and_label_clusters.py` | Every step that is missing or out of date, for both graphs side by side |
| `python detect_and_label_clusters.py <step>` | That step and every later step, up to date or not; the steps are `gn`, `cut`, `representatives`, `labels` and `check` |
| `python detect_and_label_clusters.py --dry-run` | None; it lists each step as run or skip, with the reason |
| `python detect_and_label_clusters.py --test` | `cut` to `check` on the three largest clusters of each graph, from the finished Girvan-Newman runs, into `results/test/`, on two GPUs |

## Steps

| Step | Inputs | Outputs | Time |
|---|---|---|---|
| `gn` | the edge list | `removal_log.csv`, `modularity_trace.csv`, `communities.csv`, `final_edgelist.csv`, `run.log` | about 26 h per graph, on one CPU core each |
| `cut` | the edge list, `removal_log.csv` | `multi_cut/communities_round_<N>.csv`, `multi_cut/multi_cut_summary.csv` | seconds |
| `representatives` | the cut, `data/bibliography.json`, `data/citation_edgelist.csv` | `labels/representatives.csv` | seconds |
| `labels` | `labels/representatives.csv` | `labels/cluster_labels_unresolved.csv` | |
| `check` | `labels/cluster_labels_unresolved.csv`, `labels/representatives.csv` | `labels/cluster_labels.csv`, `labels/duplicate_resolution.csv` | |

A step is due when its output is missing or older than one of its inputs, when you name it on the command line, or when an earlier step is due. Each output takes its real name only once complete.

**`gn`.** In each round, the edge with the highest betweenness comes off the graph, and on a tie the first such edge in the graph's edge order. `removal_log.csv` records each removed edge, and `state.pkl` holds the state after every round. The rounds go on until the graph has no edges left. A file named `STOP` in the run folder ends the run after its current round, and the next start resumes from `state.pkl`. `communities.csv` holds the partition at the best-modularity round.

**`cut`.** The working partition is the graph one round before the first removal that leaves a work with no edges. It has no singletons: round 10,137 in the with-seed graph, with 261 communities, and round 9,735 in the no-seed graph, with 260.

**`representatives`.** For every cluster of three or more titled works, the ten works with the highest within-cluster degree. A cluster is hub-dominated when its top work's within-cluster degree is at least five times the second's, and then the places after the top work go first to works with no direct connection to it.

**`labels`.** Each request to the model, `qwen3.5:35b` on Ollama, carries ten clusters, and the answer holds a label and a description for each. The requests go to every GPU at once. A batch with clusters missing from its answer splits in half for a second request, and a single leftover cluster gets a request of its own. Clusters still without a label get up to three more passes. Titles reach the model with straight double quotes turned into single quotes.

**`check`.** A pair of labels that share enough words counts as flagged, and the model judges each flagged pair from the two clusters' titles, in pair order. For a pair it judges to be one theme, the model writes two new labels and descriptions that set the clusters apart. Later pairs see the new labels. The first round of verdicts goes to every GPU at once, and a pair with a cluster renamed by an earlier pair gets a fresh verdict against the current labels. A rename has room for 1,000 tokens and up to three tries.

## GPUs

`labels` and `check` need Ollama. For them, the llama servers `bibvik_llm_11451` to `bibvik_llm_11460` stop, and `ollama_gpu0` to `ollama_gpu9` start, one per GPU, from `ollama/ollama` with `/home/zack/models` mounted, on ports 11440 to 11449. Each Ollama server takes one request at a time, from either graph. At the end of a run, after an error and on Ctrl-C, the Ollama containers go and the llama servers start again. The same clean-up also runs at the start of every run.

## Output

Each run has one folder, `results/<run>/`.

| File | Content | Read by |
|---|---|---|
| `removal_log.csv` | `round, from, to`, the full removal order | `cut`, 02 (dendrogram and subclusters) |
| `modularity_trace.csv` | `round, edges_removed, n_components, modularity` | 02 |
| `communities.csv` | `node_id, community_id` at the best-modularity round | 02, for the share of singletons at that round |
| `final_edgelist.csv` | The edge list of the run, unchanged | reference |
| `state.pkl`, `run.log` | Working files | `gn` |
| `multi_cut/communities_round_<N>.csv` | `node_id, community_id` at the working partition | `representatives`, 02 |
| `multi_cut/multi_cut_summary.csv` | `round, n_communities, n_singletons, largest_community` | 02 |
| `labels/representatives.csv` | `community_id, name, title, rank, within_cluster_degree, cluster_size` | `labels`, `check`, 02 |
| `labels/cluster_labels_unresolved.csv` | One row per cluster, the labels before `check` | `check` |
| `labels/cluster_labels.csv` | The same columns after `check`: `community_id, label, description, secondary_label, secondary_description, unaccounted_titles, groups_json, titles_missing_from_groups, secondary_group_size` | 02, 03 |
| `labels/duplicate_resolution.csv` | One row per flagged pair: `cluster_a, label_a, cluster_b, label_b, verdict, reasoning` | reference |
| `dendrogram/`, `subclusters/` | Built by 02 at render time | 02 |

## Keep out of git

```
analysis/gn_analysis/results/**/state.pkl
analysis/gn_analysis/results/**/run.log
analysis/gn_analysis/results/**/subclusters/*.csv
analysis/gn_analysis/results/**/gn_dendrogram.rds
analysis/gn_analysis/results/**/split_events.csv
analysis/gn_analysis/results/**/*.tmp
analysis/gn_analysis/results/test/
```

## Hazards

- **Modularity.** The modularity in `modularity_trace.csv` and the best-modularity partition in `communities.csv` are scored against the shrinking graph, so late rounds can score very high, and both are unreliable.
