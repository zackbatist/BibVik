#!/usr/bin/env bash
# Start (or resume) both Girvan-Newman runs and the chain that follows them:
# cluster detection, representatives, labelling and the duplicate-label
# report, for the with-seed and the no-seed graph. It deletes nothing and
# acts on whatever state it finds, so it is safe to run again at any time.
# Run from analysis/gn_analysis:  bash run_all.sh
cd "$(dirname "$0")"
EA=../../data/citation_edgelist_annotated.csv; EB=edgelist_annotated_no_seed.csv
A=results/annotated; B=results/annotated_no_seed
mkdir -p results

start_gn() {  # edge list, run folder, tmux session
  if pgrep -f "file=[r]un_gn_analysis.R --args $1" > /dev/null || grep -qs "Done\." "$2/run.log"; then
    echo "$2: running or finished, left alone"; return
  fi
  TMUX= tmux kill-session -t "=$3" 2>/dev/null
  mkdir -p "$2"
  TMUX= tmux new-session -d -s "$3" "Rscript run_gn_analysis.R $1 $2/ > $2/session_stdout.log 2>&1; exec bash"
  echo "$2: started in tmux session $3"
}
start_gn "$EA" "$A" girvan_newman
start_gn "$EB" "$B" girvan_newman_noseed

if pgrep -f "[p]ost_chain.sh" > /dev/null; then
  echo "chain: already running"
elif grep -qs "all steps finished" results/post_all.log; then
  echo "chain: already finished"
else
  nohup bash post_chain.sh >> results/post_all.log 2>&1 &
  echo "chain: started, log in results/post_all.log"
fi
