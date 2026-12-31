# Girvan-Newman and cluster labelling

`detect_and_label_clusters.py` runs Girvan-Newman community detection on one or more citation graphs and labels the resulting clusters with a language model.

## Methods

### Girvan-Newman

Each round removes the edge with the highest betweenness, which is the number of shortest paths between pairs of works through that edge. On a tie, the round removes the edge listed first in the edge list. The run continues until no edges remain and records the full removal order.

Each round gives one partition of the graph. The clusters are the connected components at the round before the first removal that leaves a work with no edges. Up to that round, every removal that splits a component leaves two pieces of at least two works each.

### Labels

For each cluster of at least `min_size` works with a title, the model reads the titles of all its works, ordered by within-cluster degree, which counts the links to other works in the same cluster. It writes a label of two to six words that says what most of the works are about, and a one-sentence description. Each cluster has a request of its own.

A label is written again when every word in it, apart from articles, prepositions and "and", also appears in another cluster's label. The model reads the same titles and the labels the new one must differ from.

### Group names

02 sorts the clusters into groups and writes each cluster's group to `labels/cluster_groups.csv`. The model then names every group from the labels of all its clusters. Under each group, the clusters are listed by number of works, largest first, each with its citation links to works in other clusters of the same group. The name is a phrase in title case, like the cluster labels, that says what most of the group's works are about, and it joins two subjects when a second one holds a large share of the works. All groups go in one request, so each name is written against the others. A separate request for each group then asks which of its clusters a reader would expect from the name. The share of the group's works in those clusters is the name's coverage, and the clusters left out are listed beside it. The model then writes a new name from the clusters the name leaves out and their share of the works, up to `rename_tries` times, and the name with the highest coverage is kept. The group names come from the cluster labels alone, and so from titles; the annotation plays no part in them.

### Layout

The `layout` step places every work for the cluster map in 02 with ForceAtlas2 [Jacomy et al. 2014], through the `fa2_modified` package, with Barnes-Hut approximation and starting positions from a fixed seed. A citation between two works of the same cluster weighs `layout_pull`, one between clusters weighs 1, so each cluster's works sit together while the citations between clusters place the clusters relative to each other.

## Usage

```bash
pip install igraph requests pyyaml numpy scipy fa2_modified
tmux new -s gn
cd analysis/gn_analysis
python detect_and_label_clusters.py --dry-run
python detect_and_label_clusters.py
```

The run writes its output to the terminal and to `results/detect_and_label_clusters.log`.

| Command | Effect |
|---|---|
| `python detect_and_label_clusters.py` | Runs each step that is missing or out of date, for every graph |
| `python detect_and_label_clusters.py <step>` | Starts at that step: skips the steps before it, and runs it and every later step, finished or not |
| `python detect_and_label_clusters.py --dry-run` | Lists each step as run or skip, with the reason, and runs nothing |
| `python detect_and_label_clusters.py --test` | Runs `cut`, `titles` and `labels` on the three largest clusters of each graph, into `results/test/`, on two llama servers |

The steps are `gn`, `cut`, `layout`, `titles`, `labels` and `groups`, in that order. `labels` and `groups` need the GPUs. A run started at `titles`, `labels` or `groups` leaves `layout` alone. `groups` waits for 02: until 02 has written `labels/cluster_groups.csv`, it reports that and does nothing. With no step named, a step runs when its output is missing or older than one of its inputs, and every step after a step that runs also runs. A named step runs with every step after it, and the steps before it never run.

## Steps

| Step | Inputs | Outputs in `results/<graph>/` |
|---|---|---|
| `gn` | the edge list | `removal_log.csv`, `modularity_trace.csv`, `communities.csv`, `final_edgelist.csv` |
| `cut` | the edge list, `removal_log.csv` | `cut.csv` |
| `layout` | `cut.csv`, the edge list | `layout.csv` |
| `titles` | `cut.csv`, `titles`, `full_edgelist` | `labels/cluster_titles.csv` |
| `labels` | `labels/cluster_titles.csv` | `labels/cluster_labels.csv` |
| `groups` | `labels/cluster_groups.csv` (from 02), `labels/cluster_labels.csv`, the edge list | `labels/group_labels.csv` |

A file named `STOP` in the graph's folder ends `gn` after the current round. The next start replays `removal_log.csv` against the edge list and resumes from there.

`labels` sends its requests to every GPU at once. A label over six words, or one that says no more than a label it must differ from, is asked for again with the reason, up to `label_passes` more times. If the last answer still falls short, it is kept and the log names it. The rewriting of repeated labels runs in rounds, since a new label can repeat another, up to `label_passes` more rounds after the first. Titles go to the model with straight double quotes turned into single quotes.

`labels` and `groups` send their requests to the llama.cpp servers already running, the containers that match `llama_servers`. The program reads each server's host port with `docker port`, waits until every server reports healthy, reads the model from the servers and writes it to the log. It never stops or starts a server. Each server takes one request at a time. Requests turn the prompt cache off, since a reused cache can change an answer at temperature 0.

## Configuration

The settings come from the `gn_analysis` section of `CitationAnalysis/config.yaml`, or of `CitationAnalysis/config.example.yaml` when `config.yaml` has no such section. Paths in it are relative to the repository root.

| Setting | Meaning |
|---|---|
| `graphs` | Each graph's name and edge list; the name is also its folder in `results/` |
| `titles_format`, `titles` | The titles of the works: `bibvik_json` for `bibliography.json`, or `csv` with columns `id,title` |
| `full_edgelist` | The edge list for within-cluster degree in `titles` |
| `corpus`, `generic_labels` | The subject of the corpus, and an example of labels too broad to tell clusters apart, for the prompts |
| `llama_servers` | A Docker name pattern for the running llama.cpp servers that `labels` and `groups` use |
| `min_size` | The fewest titled works a cluster needs to get a label |
| `label_passes`, `rename_tries` | Extra tries and rounds in `labels` and `groups`; rewrites per group name |
| `temperature` | The sampling temperature of every request in `labels` and `groups` (default 0, which gives the same answer on every run) |
| `layout_pull`, `layout_iterations` | The layout: how many times harder a citation inside a cluster pulls (default 10), and the ForceAtlas2 iterations (default 1000) |

## Outputs

| File in `results/<graph>/` | Content |
|---|---|
| `removal_log.csv` | `round, from, to`: the full removal order |
| `modularity_trace.csv` | `round, edges_removed, n_components, modularity`; the modularity comes from the shrinking graph, so late rounds score too high |
| `communities.csv` | `node_id, community_id` at the round with the highest modularity, which the same scoring inflates |
| `final_edgelist.csv` | The edge list of the run |
| `cut.csv` | `node_id, community_id, round` for the clusters, with the round of the cut in every row |
| `labels/cluster_titles.csv` | Every titled work of each labelled cluster: `community_id, name, title, rank, within_cluster_degree, cluster_size` |
| `labels/cluster_labels.csv` | One row per cluster: `community_id, label, description, first_label`, where `first_label` is the label before any repeated label was written again |
| `labels/cluster_groups.csv` | Written by 02: `community_id, group, papers` |
| `labels/group_labels.csv` | One row per group: `community_id` (the group number), `label, description, coverage, uncovered` |
| `layout.csv` | `node_id, x, y`: the ForceAtlas2 position of every work |
