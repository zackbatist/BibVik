# Girvan-Newman and cluster labelling

`detect_and_label_clusters.py` runs Girvan-Newman community detection on one or more citation graphs and labels the resulting clusters with a language model.

## Methods

### Girvan-Newman

Each round removes the edge with the highest betweenness, which is the number of shortest paths between pairs of works through that edge. On a tie, the round removes the edge listed first in the edge list. The run continues until no edges remain and records the full removal order.

Each round gives one partition of the graph. The clusters are the connected components at the round before the first removal that leaves a work with no edges. Up to that round, every removal that splits a component leaves two pieces of at least two works each.

### Labels

For each cluster of at least `min_size` works with a title, the model reads the titles of the `top_n` works with the highest within-cluster degree, which counts the links to other works in the same cluster. When the top work's within-cluster degree is at least `hub_ratio` times the second's, the remaining places go first to works with no direct link to the top work.

Each request to the model carries `batch_size` clusters. For each cluster, the model sorts the titles into thematic groups and writes a label and description for the largest group. A second group of three or more titles gets a secondary label.

A word-overlap test then flags pairs of labels. The model judges each flagged pair from the two clusters' titles. For a pair it judges to be one theme, it writes two new labels and descriptions that set the clusters apart.

### Group names

02 sorts the clusters into groups and writes each cluster's group to `labels/cluster_groups.csv`. The model then names every group from the labels of all its clusters. Under each group, the clusters are listed by number of works, largest first, each with its citation links to works in other clusters of the same group. The name is a phrase in title case, like the cluster labels, that says what most of the group's works are about, and it joins two subjects when a second one holds a large share of the works. All groups go in one request, so each name is written against the others. The names then go through the same word-overlap test and judgement as the cluster labels, with every cluster label of the two groups in place of titles. Last, a separate request for each group asks which of its clusters a reader would expect from the final name. The share of the group's works in those clusters is the name's coverage, and the clusters left out are listed beside it. A name with coverage below `group_min_coverage` is rewritten: the model gets the clusters the name leaves out and their share of the works, writes a new name, and the new name replaces the old one when its coverage is higher, for up to `rename_tries` tries. The rewriting comes before the word-overlap test, and a group renamed in that test gets its coverage again. The group names come from the cluster labels alone, and so from titles; the annotation plays no part in them.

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
| `python detect_and_label_clusters.py --test` | Runs `cut` to `check` on the three largest clusters of each graph, into `results/test/`, on two llama servers |

The steps are `gn`, `cut`, `representatives`, `layout`, `labels`, `check` and `groups`, in that order. `layout` needs no GPU and runs with the other steps that need none, and it comes before `labels`, so a run started at `labels`, `check` or `groups` leaves it alone. `groups` waits for 02: until 02 has written `labels/cluster_groups.csv`, it reports that and does nothing. With no step named, a step runs when its output is missing or older than one of its inputs, and every step after a step that runs also runs. A named step runs with every step after it, and the steps before it never run.

## Steps

| Step | Inputs | Outputs in `results/<graph>/` |
|---|---|---|
| `gn` | the edge list | `removal_log.csv`, `modularity_trace.csv`, `communities.csv`, `final_edgelist.csv` |
| `cut` | the edge list, `removal_log.csv` | `cut.csv` |
| `representatives` | `cut.csv`, `titles`, `full_edgelist` | `labels/representatives.csv` |
| `layout` | `cut.csv`, the edge list | `layout.csv` |
| `labels` | `labels/representatives.csv` | `labels/cluster_labels_unresolved.csv` |
| `check` | `labels/cluster_labels_unresolved.csv`, `labels/representatives.csv` | `labels/cluster_labels.csv`, `labels/duplicate_resolution.csv` |
| `groups` | `labels/cluster_groups.csv` (from 02), `labels/cluster_labels.csv`, the edge list | `labels/group_labels.csv`, `labels/group_resolution.csv` |

A file named `STOP` in the graph's folder ends `gn` after the current round. The next start replays `removal_log.csv` against the edge list and resumes from there.

`labels` sends its requests to every GPU at once. A batch with clusters missing from the answer splits in half for a second request, and a single missing cluster gets a request of its own. Clusters still without a label get up to `label_passes` more passes. Titles go to the model with straight double quotes turned into single quotes.

`check` asks the model, for each flagged pair, whether a reader can tell the two clusters apart from their labels alone, and gives a pair answered "no" two new labels. It sends its first verdicts to every GPU at once and then works through the pairs in order of cluster number. A pair that includes a cluster renamed earlier gets a new verdict on the current labels. A failed verdict or rename gets up to `rename_tries` tries. New labels can flag new pairs, so another pass follows while any flagged pair lacks a verdict on its current labels, up to `label_passes` more passes.

`labels`, `check` and `groups` send their requests to the llama.cpp servers already running, the containers that match `llama_servers`. The program reads each server's host port with `docker port`, waits until every server reports healthy, reads the model from the servers and writes it to the log. It never stops or starts a server. Each server takes one request at a time.

## Configuration

The settings come from the `gn_analysis` section of `CitationAnalysis/config.yaml`, or of `CitationAnalysis/config.example.yaml` when `config.yaml` has no such section. Paths in it are relative to the repository root.

| Setting | Meaning |
|---|---|
| `graphs` | Each graph's name and edge list; the name is also its folder in `results/` |
| `titles_format`, `titles` | The titles of the works: `bibvik_json` for `bibliography.json`, or `csv` with columns `id,title` |
| `full_edgelist` | The edge list for within-cluster degree in `representatives` |
| `corpus`, `generic_labels` | The subject of the corpus, and an example of labels too broad to tell clusters apart, for the prompts |
| `llama_servers` | A Docker name pattern for the running llama.cpp servers that `labels`, `check` and `groups` use |
| `top_n`, `hub_ratio`, `min_size` | Representatives: works per cluster, hub threshold, smallest cluster |
| `batch_size`, `label_passes`, `rename_tries` | Clusters per request, extra passes in `labels`, `check` and `groups`, tries per verdict or rename |
| `temperature` | The sampling temperature of every request in `labels`, `check` and `groups` (default 0, which gives the same answer on every run) |
| `group_min_coverage` | The coverage below which a group name is rewritten (default 0.6) |
| `layout_pull`, `layout_iterations` | The layout: how many times harder a citation inside a cluster pulls (default 10), and the ForceAtlas2 iterations (default 1000) |

## Outputs

| File in `results/<graph>/` | Content |
|---|---|
| `removal_log.csv` | `round, from, to`: the full removal order |
| `modularity_trace.csv` | `round, edges_removed, n_components, modularity`; the modularity comes from the shrinking graph, so late rounds score too high |
| `communities.csv` | `node_id, community_id` at the round with the highest modularity, which the same scoring inflates |
| `final_edgelist.csv` | The edge list of the run |
| `cut.csv` | `node_id, community_id, round` for the clusters, with the round of the cut in every row |
| `labels/representatives.csv` | `community_id, name, title, rank, within_cluster_degree, cluster_size` |
| `labels/cluster_labels_unresolved.csv` | One row per cluster, with the labels before `check` |
| `labels/cluster_labels.csv` | The same columns after `check`: `community_id, label, description, secondary_label, secondary_description, unaccounted_titles, groups_json, titles_missing_from_groups, secondary_group_size` |
| `labels/duplicate_resolution.csv` | One row per judged pair, with its last answer: `cluster_a, label_a, cluster_b, label_b, tell_apart, reasoning` |
| `labels/cluster_groups.csv` | Written by 02: `community_id, group, papers` |
| `labels/group_labels.csv` | One row per group: `community_id` (the group number), `label, description, coverage, uncovered` |
| `labels/group_resolution.csv` | One row per judged pair of group names, as in `duplicate_resolution.csv` |
| `layout.csv` | `node_id, x, y`: the ForceAtlas2 position of every work |
