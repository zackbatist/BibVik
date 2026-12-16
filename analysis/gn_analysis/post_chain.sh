#!/usr/bin/env bash
# The steps after both Girvan-Newman runs, started by run_all.sh. Each step
# writes a timestamped line to results/post_all.log; a failure stops only the
# steps that depend on it.
cd "$(dirname "$0")"
MODEL=qwen3.5:35b
A=results/annotated; B=results/annotated_no_seed
EA=../../data/citation_edgelist_annotated.csv; EB=edgelist_annotated_no_seed.csv
say() { echo "[$(date "+%F %T")] $*"; }
earliest() { ls $1/multi_cut/communities_round_*.csv | sed -E "s/.*_round_([0-9]+)\.csv$/\1/" | sort -n | head -1; }
post() {
  D=$1; E=$2
  rm -rf $D/multi_cut $D/labels
  Rscript generate_multi_cut_communities.R $E $D/removal_log.csv $D/multi_cut || { say "$D: cluster detection failed"; return 1; }
  N=$(earliest $D); say "$D: earliest cut is round $N"
  (cd ../cluster_labelling && python3 select_representatives.py ../../data/bibliography.json ../../data/citation_edgelist.csv ../gn_analysis/$D/labels --partition-csv ../gn_analysis/$D/multi_cut/communities_round_$N.csv) || { say "$D: representatives failed"; return 1; }
  say "$D: cuts and representatives done"
}
say "waiting for both GN runs to finish"
while ! { grep -q "Done\." $A/run.log 2>/dev/null && grep -q "Done\." $B/run.log 2>/dev/null; }; do sleep 300; done
say "both GN runs finished"
post $A $EA; post $B $EB
TODO=""; for X in $A $B; do [ -f $X/labels/representatives.csv ] && TODO="$TODO $X"; done
[ -n "$TODO" ] || { say "nothing to label; stopping"; exit 1; }
python3 -c "import requests" 2>/dev/null || { say "python3 cannot import requests, which label_clusters.py needs; labelling skipped"; exit 1; }
LAUNCH=$(find ~/models/ -name launch_bibvik_llm.sh -not -path "*/.git/*" 2>/dev/null | head -1)
[ -n "$LAUNCH" ] || { say "launch_bibvik_llm.sh not found under ~/models; labelling skipped"; exit 1; }
say "waiting for a GPU with under 2000 MiB used and under 10 percent busy"
while true; do
  G=$(nvidia-smi --query-gpu=index,memory.used,utilization.gpu --format=csv,noheader,nounits | awk -F", " '$2 < 2000 && $3 < 10 {print $1; exit}')
  [ -n "$G" ] && break; sleep 300
done
say "GPU $G is free; starting Ollama with $MODEL"
(cd $(dirname $LAUNCH) && bash $LAUNCH --gpu $G --model $MODEL --port 11440) || { say "launch_bibvik_llm.sh failed"; exit 1; }
curl -s -m 20 http://localhost:11440/api/tags | grep -q "\"$MODEL\"" || { say "Ollama is not serving $MODEL on port 11440; labelling skipped"; docker rm -f ollama_zack; exit 1; }
for X in $TODO; do
  N=$(earliest $X); say "$X: labelling the round $N cut"
  (cd ../cluster_labelling && python3 label_clusters.py ../gn_analysis/$X/labels/representatives.csv ../gn_analysis/$X/multi_cut/communities_round_$N.csv ../gn_analysis/$X/labels --model $MODEL --base-url http://localhost:11440) || { say "$X: labelling failed"; continue; }
  say "$X: checking labels that look alike"
  (cd ../cluster_labelling && python3 resolve_duplicate_labels.py ../gn_analysis/$X/labels/cluster_labels.csv ../gn_analysis/$X/labels/representatives.csv ../gn_analysis/$X/labels --model $MODEL --base-url http://localhost:11440) || say "$X: duplicate-label check failed"
done
docker rm -f ollama_zack
say "all steps finished"
