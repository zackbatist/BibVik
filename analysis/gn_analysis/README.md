# Girvan-Newman and cluster labelling

`detect_and_label_clusters.py` runs every step from the Girvan-Newman runs to the final cluster labels, for the with-seed and the no-seed graph, in one program. A render never runs it: Girvan-Newman takes about 26 hours, and labelling needs the GPUs. `02_network_structure.qmd` and `03_joined_descriptions.qmd` read its finished outputs from `results/<run>/`.

## Graphs

| | With seed | No seed |
|---|---|---|
| Edge list | `data/citation_edgelist_annotated.csv` | `analysis/gn_analysis/edgelist_annotated_no_seed.csv` |
| Directed edges | 30,155 | 29,786 |
| Undirected edges Girvan-Newman sees | 30,153 | 29,784 |
| Nodes | 18,936 | 18,935 |
| Components at the start | 1 | 1 |
| Run folder | `results/annotated` | `results/annotated_no_seed` |

The no-seed list drops the seed paper (`lund2021`) and its outgoing edges. Both lists have a `source,target` header. Representative selection reads the full edge list, `data/citation_edgelist.csv`, and the titles in `data/bibliography.json`.

## Running it

On the server, inside one tmux session:

```bash
tmux new -s bibvik
cd ~/models/BibVik/CitationAnalysis && source .venv/bin/activate && cd ../analysis/gn_analysis
python detect_and_label_clusters.py --dry-run   # each step for each graph, as run or skip, with the reason
python detect_and_label_clusters.py             # every step that is missing or out of date
```

Detach with `Ctrl+b`, `d`, and attach again with `tmux attach -t bibvik`. Every line the program prints also goes to `results/detect_and_label_clusters.log`, with a timestamp and the graph it belongs to.

| Command | What it does |
|---|---|
| `python detect_and_label_clusters.py` | Every step that is missing or out of date, for both graphs side by side |
| `python detect_and_label_clusters.py <step>` | That step and every step after it, even if up to date; the steps are `gn`, `cut`, `representatives`, `labels`, `check` |
| `python detect_and_label_clusters.py --dry-run` | Each step as run or skip, with the reason; runs nothing |
| `python detect_and_label_clusters.py --test` | `cut` to `check` on the 3 largest clusters of each graph, from the finished Girvan-Newman runs, into `results/test/`, on 2 GPUs |

The venv needs `igraph` and `requests` (`pip install igraph requests`).

## Steps

| Step | Reads | Writes | Time |
|---|---|---|---|
| `gn` | the edge list | `removal_log.csv`, `modularity_trace.csv`, `communities.csv`, `final_edgelist.csv`, `run.log` | about 26 h on one CPU core per graph |
| `cut` | the edge list, `removal_log.csv` | `multi_cut/communities_round_<N>.csv`, `multi_cut/multi_cut_summary.csv` | seconds |
| `representatives` | the cut, `data/bibliography.json`, `data/citation_edgelist.csv` | `labels/representatives.csv` | seconds |
| `labels` | `labels/representatives.csv` | `labels/cluster_labels_unresolved.csv` | about 3 min on 10 GPUs |
| `check` | `labels/cluster_labels_unresolved.csv`, `labels/representatives.csv` | `labels/cluster_labels.csv`, `labels/duplicate_resolution.csv` | about 5 to 20 min on 10 GPUs |

A step runs when its output is missing or older than one of its inputs, when it is named on the command line, or when an earlier step runs. Every output is written under a temporary name and renamed when complete, so an interrupted step never leaves a file that looks finished. No step modifies its own input.

**`gn`.** Each round removes the edge with the highest betweenness, taking the first such edge when several tie, and records it in `removal_log.csv`. The run continues until no edges are left, because 02 replays the removal order past the cut for its subclusters. The state is saved to `state.pkl` after every round. A file named `STOP` in the run folder stops the run cleanly after its current round, and running the program again resumes it. `communities.csv` holds the best-modularity round, which the project does not use as its cut (see Hazards).

**`cut`.** The removal log is replayed against the graph until the first removal where either end of the edge has no other edge left. The components one round earlier are the working partition. Up to that round, every split divides a component into two pieces of at least two works each. After it, nearly every split detaches one work from a component made of a citing paper and works cited only by that paper. The working partition has no singletons: round 10,137 in the with-seed graph (261 communities) and round 9,735 in the no-seed graph (260 communities).

**`representatives`.** For every cluster of at least 3 works with a title, the 10 works with the highest within-cluster degree. When the top work's within-cluster degree is at least 5 times the second's, the cluster is hub-dominated, and the remaining places go first to works not directly connected to the top work.

**`labels`.** The model, `qwen3.5:35b` on Ollama, gets 10 clusters per request and writes a label and description for each. The batches are spread over every GPU. A batch with clusters missing from the answer is split in half and asked again, and a single cluster left over gets a request of its own. Clusters still without a label get up to 3 more passes. Straight double quotes in titles become single quotes before the model sees them, because a stray quote mark breaks the model's answer.

**`check`.** Pairs of labels that share enough words are flagged, and the model judges each pair from the clusters' titles, in pair order. For a pair judged the same theme, the model writes two new, distinct labels and descriptions; the clusters themselves never merge. Later pairs see the new labels. All verdicts are first asked in parallel, and a pair whose cluster an earlier pair renamed is judged again against the current labels. A rename gets up to 1,000 tokens and up to 3 tries.

## GPUs

`labels` and `check` call Ollama. Before them, the program stops the `bibvik_llm_*` containers, starts `ollama_gpu0`, `ollama_gpu1` and so on (`ollama/ollama`, with `/home/zack/models` mounted, ports 11440 and up) on every GPU, and loads the model on each. Each server handles one request at a time, from either graph. On exit, on an error or on Ctrl-C, the program removes the Ollama containers and starts every stopped `bibvik_llm_*` container. It does the same at startup, which repairs a run that was killed before it could. It does not check whether anything else is using the llama servers.

## Output

Each run writes one folder, `results/<run>/`.

| File | Content | Read by |
|---|---|---|
| `removal_log.csv` | `round, from, to`, the full removal order | `cut`, 02 (dendrogram and subclusters) |
| `modularity_trace.csv` | `round, edges_removed, n_components, modularity` | 02 |
| `communities.csv` | `node_id, community_id` at the best-modularity round | 02, for the share of singletons at that round |
| `final_edgelist.csv` | The edge list the run used, unchanged | reference |
| `state.pkl`, `run.log` | Working files | the run itself |
| `multi_cut/communities_round_<N>.csv` | `node_id, community_id` at the working partition | `representatives`, 02 |
| `multi_cut/multi_cut_summary.csv` | `round, n_communities, n_singletons, largest_community` | 02 |
| `labels/representatives.csv` | `community_id, name, title, rank, within_cluster_degree, cluster_size` | `labels`, `check`, 02 |
| `labels/cluster_labels_unresolved.csv` | One row per cluster, the labels before the check | `check` |
| `labels/cluster_labels.csv` | The same columns after the check: `community_id, label, description, secondary_label, secondary_description, unaccounted_titles, groups_json, titles_missing_from_groups, secondary_group_size` | 02, 03 |
| `labels/duplicate_resolution.csv` | One row per flagged pair: `cluster_a, label_a, cluster_b, label_b, verdict, reasoning` | reference |
| `dendrogram/`, `subclusters/` | Built by 02 when it renders | 02 |

## Testing

The program was tested against the runs committed in bb8c239, made with the R scripts it replaces. From those runs' removal logs, `cut` writes cut files byte-identical to the committed ones (round 8,498 with 284 communities, and round 8,103 with 274). `gn` removed the same edges in the same order as the committed removal log over the first 12 rounds and over 40 rounds from each of rounds 8,481, 15,001 and 21,001, including 110 rounds where several edges tied for the highest betweenness. `labels` and `check` were run end to end against stand-in model servers.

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

- **Modularity.** Girvan-Newman scores modularity against the shrinking graph, so late rounds can score very high. The cut comes from the removal log, so it is unaffected. The best-scoring partition in `communities.csv` and any modularity figure quoted from the traces are unreliable.
- **igraph in R.** 02 calls `as_undirected()`, which igraph added in 2.0. The server has igraph 1.6.0, so render 02 locally.
- **Commits.** The program writes results; committing them stays manual.
