cd /share/chip-test
for part in ${PARTS:-look cpu night}; do
  echo "== $part"
  setsid -w nice -n 5 python3 bench.py $part 2>&1
done
echo "== done"
