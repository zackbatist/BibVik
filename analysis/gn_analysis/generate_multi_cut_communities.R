#!/usr/bin/env Rscript
# ============================================================
# Write the working Girvan-Newman partition: the connected components
# at the last round before the run first detaches a single work.
#
# Up to that round, every edge removal that splits a component leaves
# two pieces with at least two works each. From that round on, the
# run mostly peels single works off star-shaped components (one
# citing paper and the works only it cites): every leaf edge in a
# star has the same betweenness, so each round takes one leaf from
# the largest star. Cutting before the first detachment keeps that
# peeling out of the partition.
#
# Replays removal_log.csv against the original graph, finds the first
# round whose removed edge has an endpoint of degree 1, and writes the
# components as they stood one round earlier, as node_id, community_id
# (same format as communities.csv from run_gn_analysis.R).
#
# Usage:
#   Rscript generate_multi_cut_communities.R path/to/edgelist.csv path/to/removal_log.csv path/to/output_dir
# ============================================================

suppressPackageStartupMessages(library(igraph))

args <- commandArgs(trailingOnly = TRUE)
if (length(args) < 3) {
  stop("Usage: Rscript generate_multi_cut_communities.R <edgelist_csv> <removal_log_csv> <output_dir>")
}
edgelist_file    <- args[1]
removal_log_file <- args[2]
output_dir       <- args[3]

dir.create(output_dir, showWarnings = FALSE, recursive = TRUE)

cat("Loading edge list from", edgelist_file, "\n")
edges_df <- read.csv(edgelist_file, stringsAsFactors = FALSE)
g <- graph_from_data_frame(edges_df[, c("source", "target")], directed = TRUE)
g <- as.undirected(g, mode = "collapse")
cat("Graph loaded:", vcount(g), "nodes,", ecount(g), "edges\n")

cat("Loading removal log from", removal_log_file, "\n")
removal_log <- read.csv(removal_log_file, stringsAsFactors = FALSE)
removal_log <- removal_log[order(removal_log$round), ]

g_live <- g
cut_round <- NA_integer_

for (i in seq_len(nrow(removal_log))) {
  eid <- get.edge.ids(g_live, c(removal_log$from[i], removal_log$to[i]))
  if (eid == 0) next

  if (min(degree(g_live, c(removal_log$from[i], removal_log$to[i]))) == 1) {
    cut_round <- removal_log$round[i] - 1L
    break
  }

  g_live <- delete_edges(g_live, eid)
}

if (is.na(cut_round)) stop("The removal log never detaches a single work.")
if (cut_round < 1) stop("The first removal already detaches a single work.")

comp <- components(g_live)
out_df <- data.frame(node_id = V(g_live)$name, community_id = comp$membership)
out_path <- file.path(output_dir, sprintf("communities_round_%d.csv", cut_round))
write.csv(out_df, out_path, row.names = FALSE)

n_singletons <- sum(comp$csize[comp$membership] == 1)
cat(sprintf("First single-work detachment at round %d. Cut at round %d: %d communities, %d singletons, largest=%d -- wrote %s\n",
            cut_round + 1L, cut_round, comp$no, n_singletons, max(comp$csize), out_path))

summary_df <- data.frame(
  round = cut_round, n_communities = comp$no, n_singletons = n_singletons,
  largest_community = max(comp$csize)
)
write.csv(summary_df, file.path(output_dir, "multi_cut_summary.csv"), row.names = FALSE)
cat("Wrote summary:", file.path(output_dir, "multi_cut_summary.csv"), "\n")