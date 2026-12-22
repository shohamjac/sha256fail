# CDKM adder, adjusted (literature reconstruction)

A reconstruction of the Bitcoin mining oracle of "Kardashev scale Quantum Computing for
Bitcoin Mining" by Dallaire-Demers et al.
([arXiv:2603.25519](https://arxiv.org/abs/2603.25519)), in the paper's baseline
configuration with CDKM ripple-carry adders. "Adjusted" because the paper hashes a header
with three compressions and this problem needs five, and because the paper's modules had to
be completed into a circuit; both are set out below. It is rebuilt as a Kickmix circuit for
the problem `bitcoin-mining-v1` and verified like any other submission.

| | This | Baseline |
|---|---:|---:|
| Qubits (Q) | 1,945 | 2,000 |
| Toffolis per shot (C) | 498,720 | 262,158 |
| Score (Q × C) | 970,010,400 | 524,316,000 |
| Reaction depth (D) | 215,102 | 108,224 |

Verified at full strength before it was committed: 2,848 shots on 16 real blocks and
1,048,576 random shots, all correct.

The comparison with the baseline is not like for like. The baseline's adder clears its
carries by measurement and costs 31 Toffolis; the CDKM adder uses no measurement and costs
61.

## What the paper gives

The paper prices an oracle for the double SHA-256 of an 80-byte header, which is three
compressions. It gives a list of reversible modules (Appendix A) and a gate ledger
(Table 1), not a circuit, and the estimator repository it cites was not public when this
was written. Its figures for one forward pass over three compressions:

| | Paper |
|---|---:|
| Qubits, without the search register and the comparison | 833 |
| Additions modulo 2^32 | 1,800 |
| Boolean Toffolis (Ch and Maj) | 18,432 |
| Toffolis, at 63 per addition | 131,832 |

Its oracle is twice the forward pass plus a comparison.

## What was reconstructed

- **Registers.** State words a to h, a 16-word message ring, two 32-bit scratch words S and
  T, and one clean carry ancilla.
- **Additions.** The ripple-carry adder of Cuccaro, Draper, Kutin and Moulton
  (arXiv:quant-ph/0410184), with the carry rippling through the addend. X, CNOT and
  Toffoli only.
- **Sigma layers.** CNOTs into S, added, cleared with the same CNOTs.
- **Ch and Maj.** Written into S with T as scratch, by the paper's equations (19) to (29):
  one Toffoli per bit for Ch, two for Maj.
- **Round and schedule.** Seven additions per round and three per schedule step, in place
  over ring slot t mod 16. The eight final additions of a compression are full additions.
- **Comparison.** The paper's 256-bit less-than test: each 32-bit slice of the hash goes
  through a CDKM adder that hands its borrow to the next, the last borrow is the flag, the
  slices are left dirty and the sequence is replayed backwards.
- **Oracle.** Hash, compare, flip the sign, then everything backwards.

`build.py` asserts that the forward pass has exactly 5/3 of the paper's additions and
Boolean Toffolis, not counting the rewinds below: 3,000 and 30,720.

## What had to be added

The paper's modules do not make a complete reversible circuit. These choices are this
project's, not the paper's.

- **Five compressions.** This problem hashes the coinbase as well as the header. The five
  compressions are chained as in [`../bitcoin-mining-baseline`](../bitcoin-mining-baseline).
- **A state register per compression.** The paper's 833 qubits are one working set. Each
  compression's result has to be held until the backward pass, so there are five 256-qubit
  state registers: 1,024 qubits more than one.
- **Rewinding the ring.** The paper lists one ring and counts nothing for clearing it
  between compressions. Here the schedule is rewound after each compression but the last:
  576 additions each way that the paper's ledger does not have, 70,272 Toffolis.
- **Erasing Ch and Maj by measurement.** The paper resets them each round and counts their
  Toffolis once. That fits only erasure by measurement, which the paper names for its
  adders. The word is measured in the X basis and the phase is fixed with CZ gates.
  Repeating the Toffolis instead would add 61,440.
- **One value in S at a time.** The paper's round holds Sigma1, Ch, Sigma0, Maj and
  Sigma0 + Maj together, which S and T cannot. Each is written into S, added to h and
  cleared in turn. The addition count stays at seven.
- **Constants through S.** A round constant, an initial hash value or a classical input
  word is written into S and added with the same adder. The paper cites a constant adder
  but charges it as one addition.
- **61 Toffolis per addition, not 63.** The paper charges 2n − 1, the CDKM adder with a
  carry out. Modulo 2^32 the same adder has 2n − 3. The comparison's slices do pass a carry
  on and have 63.

Where the qubits go: 80 in the search register, 1,280 in the five states, 512 in the ring,
64 in S and T, 1 carry ancilla and 8 borrows of the comparison.

Where the Toffolis go:

| Part | Count |
|---|---:|
| 6,000 additions of the five compressions, forward and backward, at 61 | 366,000 |
| 1,152 additions of the schedule rewinds, at 61 | 70,272 |
| Ch and Maj: 640 rounds at 96 | 61,440 |
| The comparison: 16 slices at 63 | 1,008 |
| Total | 498,720 |

The paper's own formula, scaled to five compressions, gives 440,448: no rewinds, and 63
per addition.

## The other way to complete it

Giving every compression its own ring instead of rewinding one removes the 1,152 extra
additions, so the gate count is the paper's ledger with the cheaper adder, and the width
grows by four rings:

```bash
uv run --project ../../sha256_verifier python build.py --ring-per-compression /tmp/kardashev
```

That circuit has 3,993 qubits and 428,448 Toffolis, score 1,710,792,864, and also passes
the verifier at full strength. The one in this directory has the better score.

## Rebuild and verify

```bash
uv run --project ../../sha256_verifier python build.py
```

```bash
uv run --project ../../sha256_verifier sha-verify run circuit.kmb.zst --problem bitcoin-mining-v1
```

`build.py` takes the registers, the block layout, the classical target and the `hashlib`
check from the baseline's `build.py`, and does not import the verifier.
