"""A reconstruction of the Bitcoin mining oracle of "Kardashev scale Quantum Computing for
Bitcoin Mining" (Dallaire-Demers and the BTQ Technologies Team, arXiv:2603.25519), in the
paper's baseline configuration: CDKM ripple-carry adders.

The paper gives a gate ledger and a list of reversible modules (its Appendix A), not a
circuit, and the estimator repository it cites was not public when this was written. So
this file is written from the paper alone. What is taken from the paper:

- Registers: state words a..h, a 16-word message ring W, two 32-bit scratch words S and T,
  and one clean carry ancilla c.
- Add32 is the ripple-carry adder of Cuccaro, Draper, Kutin and Moulton
  (arXiv:quant-ph/0410184) on the single carry ancilla.
- Sigma and sigma layers are CNOTs into a scratch word.
- Ch is written into a word with one Toffoli per bit, eqs. (19)-(23), and Maj with two,
  eqs. (24)-(29), each using T as scratch.
- A round is seven additions; a message-schedule step is three, in place over the ring
  slot t mod 16; the feed-forward is eight. So a compression is 600 additions and
  64 x 96 = 6,144 Boolean Toffolis, as in the paper's Table 1.
- The oracle computes the hash, runs a 256-bit less-than test in 32-bit CDKM slices that
  leave their workspace dirty, flips the sign, and replays everything backwards.

What the paper leaves open, and how it is settled here:

- **Five compressions instead of three.** The paper hashes an 80-byte header twice. The
  problem `bitcoin-mining-v1` also hashes the coinbase, so it has five compressions. They
  are chained as in this benchmark's baseline (../bitcoin-mining-baseline).
- **Where the intermediate values live.** The paper's width, 833 qubits, is one state, one
  ring, S, T and c. A correct oracle must also hold each compression's result until the
  backward pass, so each of the five compressions has its own 256-qubit state register.
- **Reusing the ring.** The paper lists one ring and counts no gates for clearing it between
  compressions. Both cannot hold. `SHARED_RING = True` keeps the one ring and rewinds the
  schedule after each compression but the last, which the paper's ledger does not count.
  `SHARED_RING = False` gives each compression its own ring, so the gate count is the
  paper's ledger and the width grows instead.
- **Erasing Ch and Maj.** The paper resets them every round but counts their Toffolis once.
  That fits only erasure by measurement, which the paper names for its adders, so the word
  is measured in the X basis and the phase is fixed with CZ gates.
- **Scratch words.** The paper's round holds Sigma1, Ch, Sigma0, Maj and T2 = Sigma0 + Maj
  at once, which is more than S and T. Here each is written into S, added to h and cleared
  before the next, which is still seven additions.
- **Constants.** A round constant, an initial hash value or a classical word is written
  into S, added with Add32 and cleared. The paper cites a constant adder but charges it as
  one Add32.

Counts. The paper charges 2n - 1 = 63 Toffolis per Add32. That is the CDKM adder with a
carry out; modulo 2^32 the same adder has 2n - 3 = 61, which is what is built here. The
comparison's slices do pass a carry on and have 63. `build.py` asserts the forward pass has
exactly 5/3 of the additions and Boolean Toffolis of the paper's Table 1 (three
compressions).

Usage, from this directory:

    uv run --project ../../sha256_verifier python build.py
    uv run --project ../../sha256_verifier python build.py --ring-per-compression OUT_DIR
"""

from __future__ import annotations

import collections
import importlib.util
import pathlib
import sys

import kickmix as km

# The registers, the block layout, the classical target and the hashlib check are shared
# with the baseline of this problem. The adders, the Boolean layers, the round, the
# schedule and the comparison are built here.
_spec = importlib.util.spec_from_file_location(
    'bitcoin_baseline_build', pathlib.Path(__file__).parent.parent / 'bitcoin-mining-baseline' / 'build.py')
baseline = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(baseline)

WORD, K, IV = baseline.WORD, baseline.K, baseline.IV
PAD256, PAD640 = baseline.PAD256, baseline.PAD640
BIG_SIGMA0, BIG_SIGMA1 = baseline.BIG_SIGMA0, baseline.BIG_SIGMA1
SMALL_SIGMA0, SMALL_SIGMA1 = baseline.SMALL_SIGMA0, baseline.SMALL_SIGMA1

# The paper's Table 1, one forward double SHA-256 of a header: three compressions.
TABLE_1 = {'compressions': 3, 'round_and_schedule_adders': 1776, 'feed_forward_adders': 24,
           'boolean_toffolis': 18432, 'toffolis': 131832}


class KardashevCdkmOracle(baseline.BitcoinOracleBuilder):
    """Emits the oracle into a `km.CircuitBuilder`.

    From the baseline it keeps the nine registers, `xor`, `xor_constant`, `step`, the undo
    list, `new_state`, `apply_mask` and the classical `target`.
    """

    SHARED_RING = True

    def __init__(self) -> None:
        b = self.b = km.CircuitBuilder()
        self.extranonce = b.create_quantum_register(48, 'extranonce')
        self.nonce = b.create_quantum_register(32, 'nonce')
        self.midstate = b.create_classical_register(256, 'midstate')
        self.tail = b.create_classical_register(464, 'tail')
        self.version = b.create_classical_register(32, 'version')
        self.prev_hash = b.create_classical_register(256, 'prev_hash')
        self.time = b.create_classical_register(32, 'time')
        self.bits = b.create_classical_register(32, 'bits')
        self.mask = b.create_classical_register(96, 'mask')
        self.s = b.alloc_qubits(WORD)  # Scratch word S: every value that is added passes through it.
        self.t = b.alloc_qubits(WORD)  # Scratch word T, used by Ch and Maj.
        self.carry = b.alloc_qubits(1)[0]  # The clean carry ancilla c.
        self.outcomes = b.alloc_bits(WORD)  # Measurement results of an erased word.
        self.shared_ring = self.words(b.alloc_qubits(16 * WORD)) if self.SHARED_RING else None
        self.undo = []
        self.count: collections.Counter[str] = collections.Counter()

    # Add32.

    def cdkm_gates(self, x: list, y: list, carry: km.q, carry_out: km.q) -> list[tuple]:
        """The gates of the full CDKM adder: `y += x + carry`, and `carry_out ^=` the carry out.

        The carry ripples through `x`: after MAJ on bit i, `x[i]` holds the carry into bit
        i + 1, and UMA puts `x[i]` back while writing the sum bit into `y[i]`. `carry` is
        left unchanged. The carry out of the top bit is x ^ (x ^ c)(x ^ y), written straight
        into `carry_out` by one Toffoli, so n bits take 2n - 1 Toffolis: the paper's figure.
        """
        n = len(x)
        carries = [carry, *x[:n - 1]]
        top = n - 1
        gates: list[tuple] = []
        for i in range(top):  # MAJ.
            gates += [('cx', x[i], y[i]), ('cx', x[i], carries[i]), ('ccx', carries[i], y[i], x[i])]
        gates += [('cx', x[top], y[top]), ('cx', x[top], carries[top]), ('cx', x[top], carry_out),
                  ('ccx', carries[top], y[top], carry_out),
                  ('cx', x[top], carries[top]), ('cx', carries[top], y[top])]
        for i in reversed(range(top)):  # UMA.
            gates += [('ccx', carries[i], y[i], x[i]), ('cx', x[i], carries[i]), ('cx', carries[i], y[i])]
        return gates

    def cdkm(self, x: km.array, y: km.array, *, carry: km.q | None = None, carry_out: km.q | None = None,
             inverse: bool = False) -> None:
        """`y += x + carry`, the CDKM ripple-carry adder; `inverse` subtracts instead.

        `carry` is the carry into bit 0, by default the clean ancilla.

        With `carry_out` this is the full adder, 2n - 1 Toffolis. Without it the sum is
        modulo 2^n, which is the full adder on the low n - 1 bits with the top bit of `y`
        as its carry out, and one CNOT for the top bit of `x`: 2n - 3 Toffolis.
        """
        xs, ys = [x[i] for i in range(len(x))], [y[i] for i in range(len(y))]
        carry = self.carry if carry is None else carry
        if carry_out is None:
            gates = self.cdkm_gates(xs[:-1], ys[:-1], carry, ys[-1]) + [('cx', xs[-1], ys[-1])]
            self.count['add32'] += 1
        else:
            gates = self.cdkm_gates(xs, ys, carry, carry_out)
            self.count['add32_with_carry_out'] += 1
        cx, ccx = self.b.cx, self.b.ccx
        for gate in (reversed(gates) if inverse else gates):  # Every gate is its own inverse.
            if gate[0] == 'cx':
                cx(gate[1], gate[2])
            else:
                ccx(gate[1], gate[2], gate[3])

    def load(self, value: int | km.array) -> None:
        """`S ^= value`, a constant or a word of classical bits. Its own inverse."""
        if isinstance(value, int):
            ones = [self.s[k] for k in range(WORD) if (value >> k) & 1]
            if ones:
                self.b.x(ones)
        else:
            self.b.cx(value, self.s)  # X under a classical condition.

    # Addition steps for `step`: `target += something`, or `-=` when `subtract` is set.

    def add_word(self, x: km.array, target: km.array, subtract: bool) -> None:
        """`target += x` for a word of qubits."""
        self.cdkm(x, target, inverse=subtract)

    def add_value(self, value: int | km.array, target: km.array, subtract: bool) -> None:
        """`target += value` for a constant or a classical word: written into S, added, cleared."""
        self.load(value)
        self.cdkm(self.s, target, inverse=subtract)
        self.load(value)

    def sigma_into_s(self, source: km.array, sigma: tuple[tuple[int, ...], int | None]) -> None:
        """`S ^= sigma(source)` with CNOTs. Applying it twice restores S."""
        rotations, shift = sigma
        for r in rotations:  # Bit i of a right rotation by r is bit i + r of the source.
            self.b.cx(km.array([source[(i + r) % WORD] for i in range(WORD)]), self.s)
        if shift is not None:  # A right shift drops the bits that would wrap around.
            self.b.cx(source[shift:], self.s[:WORD - shift])

    def add_sigma(self, source: km.array, sigma, target: km.array, subtract: bool) -> None:
        """`target += sigma(source)`."""
        self.sigma_into_s(source, sigma)
        self.cdkm(self.s, target, inverse=subtract)
        self.sigma_into_s(source, sigma)

    def erase_s(self, pairs: list[tuple[km.array, km.array]]) -> None:
        """Measures S away. S must hold the XOR of the ANDs of `pairs`.

        An X-basis measurement resets each qubit. A result of 1 leaves a phase of -1 exactly
        when the qubit was 1, which a CZ on each pair, under that result, cancels.
        """
        self.b.hmr(self.s, self.outcomes)
        for u, v in pairs:
            self.b.ccz(self.outcomes, u, v)  # A classical control: `CZ u v if outcome`.

    def add_ch(self, e: km.array, f: km.array, g: km.array, target: km.array, subtract: bool) -> None:
        """`target += Ch(e, f, g)`, with Ch = g ^ (e & (f ^ g)) written into S: eqs. (19)-(23)."""
        b, s, t = self.b, self.s, self.t
        b.cx(g, s)  # C <- z
        b.cx(f, t)  # T <- y ^ z
        b.cx(g, t)
        b.ccx(e, t, s)  # C ^= x & T
        b.cx(g, t)  # T <- 0
        b.cx(f, t)
        self.count['boolean_toffolis'] += WORD
        self.cdkm(s, target, inverse=subtract)
        b.cx(g, s)  # S = e & (f ^ g) = (e & f) ^ (e & g)
        self.erase_s([(e, f), (e, g)])

    def add_maj(self, a: km.array, b_: km.array, c: km.array, target: km.array, subtract: bool) -> None:
        """`target += Maj(a, b, c)`, with Maj = (a & b) ^ (c & (a ^ b)) written into S: eqs. (24)-(29)."""
        b, s, t = self.b, self.s, self.t
        b.ccx(a, b_, s)  # M ^= x & y
        b.cx(a, t)  # T <- x ^ y
        b.cx(b_, t)
        b.ccx(c, t, s)  # M ^= z & T
        b.cx(b_, t)  # T <- 0
        b.cx(a, t)
        self.count['boolean_toffolis'] += 2 * WORD
        self.cdkm(s, target, inverse=subtract)
        self.erase_s([(a, b_), (c, a), (c, b_)])

    # SHA-256.

    def round(self, t: int, state: list[km.array], w: list[km.array]) -> list[km.array]:
        """One round in place, seven additions; returns the registers now holding a..h.

        h collects T1 = h + Sigma1(e) + Ch(e,f,g) + K_t + W_t, d += T1 is the new e, and
        h += Sigma0(a) + Maj(a,b,c) is the new a. The other registers are relabelled.
        """
        a, b, c, d, e, f, g, h = state
        self.step(self.add_sigma, e, BIG_SIGMA1, h)
        self.step(self.add_ch, e, f, g, h)
        self.step(self.add_value, K[t], h)
        self.step(self.add_word, w[t % 16], h)  # h now holds T1.
        self.step(self.add_word, h, d)  # d now holds the new e.
        self.step(self.add_sigma, a, BIG_SIGMA0, h)
        self.step(self.add_maj, a, b, c, h)  # h now holds the new a.
        return [h, a, b, c, d, e, f, g]

    def schedule(self, t: int, w: list[km.array], *, rewind: bool = False) -> None:
        """Turns W_(t-16) into W_t in place in ring slot t mod 16, three additions, or back again.

        W_t = sigma1(W_(t-2)) + W_(t-7) + sigma0(W_(t-15)) + W_(t-16), added in the paper's order.
        """
        target = w[t % 16]
        steps = [
            lambda: self.step(self.add_sigma, w[(t - 2) % 16], SMALL_SIGMA1, target, subtract=rewind),
            lambda: self.step(self.add_word, w[(t - 7) % 16], target, subtract=rewind),
            lambda: self.step(self.add_sigma, w[(t - 15) % 16], SMALL_SIGMA0, target, subtract=rewind),
        ]
        for emit in (reversed(steps) if rewind else steps):
            emit()

    def compress(self, state: list[km.array], load_block, feed_forward: list, *, last: bool = False) -> None:
        """`state = compress(state, block)`.

        Args:
            state: Holds the starting chaining value; ends as the new one.
            load_block: XORs the block into the ring it is given, which is all zero before.
            feed_forward: The starting chaining value again, as eight words: constants,
                classical bits or qubits.
            last: The last compression of the forward pass, whose ring is never cleared.
        """
        w = self.shared_ring if self.SHARED_RING else self.words(self.b.alloc_qubits(16 * WORD))
        load_block(w)
        registers = list(state)
        for t in range(64):
            if t >= 16:
                self.schedule(t, w)
            registers = self.round(t, registers, w)
        assert all(now is start for now, start in zip(registers, state)), 'state registers did not line up'
        for word, value in zip(state, feed_forward):
            is_qubits = not isinstance(value, int) and isinstance(value[0], km.q)
            self.step(self.add_word if is_qubits else self.add_value, value, word)
        if self.SHARED_RING and not last:
            # Not in the paper's ledger: the one ring must be zero again for the next block.
            for t in reversed(range(16, 64)):
                self.schedule(t, w, rewind=True)
            load_block(w)

    def hash(self) -> list[km.array]:
        """Computes the block hash with five compressions; returns the eight words holding it."""
        iv = list(IV)

        def coinbase_block(w) -> None:  # extranonce ‖ tail. W_0 and the top half of W_1 are the extranonce.
            self.xor(self.extranonce[0:32], w[0])
            self.xor(self.extranonce[32:48], w[1][16:32])
            self.xor(self.tail[0:16], w[1][0:16])
            for j in range(2, 16):
                self.xor(self.tail[16 + WORD * (j - 2):16 + WORD * (j - 1)], w[j])

        midstate = self.words(self.midstate)
        inner1 = self.new_state(midstate)
        self.compress(inner1, coinbase_block, midstate)

        def digest_block(digest: list[km.array]):  # A 32-byte digest and its padding.
            def load(w) -> None:
                for j in range(8):
                    self.xor(digest[j], w[j])
                    self.xor_constant(PAD256[j], w[8 + j])
            return load

        root = self.new_state(iv)
        self.compress(root, digest_block(inner1), iv)

        def header_block_1(w) -> None:  # version ‖ prev_hash ‖ root[0:28].
            self.xor(self.version, w[0])
            for j, word in enumerate(self.words(self.prev_hash)):
                self.xor(word, w[1 + j])
            for j in range(7):
                self.xor(root[j], w[9 + j])

        mid = self.new_state(iv)
        self.compress(mid, header_block_1, iv)

        def header_block_2(w) -> None:  # root[28:32] ‖ time ‖ bits ‖ nonce ‖ pad640.
            self.xor(root[7], w[0])
            self.xor(self.time, w[1])
            self.xor(self.bits, w[2])
            self.xor(self.nonce, w[3])
            for j, value in enumerate(PAD640):
                self.xor_constant(value, w[4 + j])

        inner2 = self.new_state(mid)
        self.compress(inner2, header_block_2, mid)

        digest = self.new_state(iv)
        self.compress(digest, digest_block(inner2), iv, last=True)
        return digest

    # The oracle.

    def phase(self, digest: list[km.array]) -> None:
        """Flips the phase when the masked hash, as a 256-bit integer v, is below the target.

        The paper's test: every 32-bit slice goes through a CDKM adder and the borrow is
        passed on to the next, the last one being the flag. `v < target` is the carry out
        of `~v + target`. The slices are left holding the sums; replaying the sequence
        backwards restores them. The target is zero below bit 160, so the five low slices
        add zero: they are kept because the paper's test is 256 bits wide.
        """
        b = self.b
        target = self.target()  # 96 classical bits: the target from bit 160 up.
        borrows = b.alloc_qubits(8)
        # Bit 8 j + i of slice k of v is bit i of byte 4 k + j of the digest: bit 8 (3 - j) + i of word k.
        slices = [km.array([digest[k][8 * (3 - j) + i] for j in range(4) for i in range(8)]) for k in range(8)]

        def compare(k: int, inverse: bool) -> None:
            carry = borrows[k - 1] if k else None
            if k >= 5:
                self.load(target[WORD * (k - 5):WORD * (k - 4)])
            self.cdkm(self.s, slices[k], carry=carry, carry_out=borrows[k], inverse=inverse)
            if k >= 5:
                self.load(target[WORD * (k - 5):WORD * (k - 4)])

        for k in range(8):
            b.x(slices[k])  # ~v
            compare(k, False)
        b.z(borrows[7])
        for k in reversed(range(8)):
            compare(k, True)
            b.x(slices[k])
        b.free(borrows)

    def build(self) -> km.Circuit:
        digest = self.hash()
        self.forward = collections.Counter(self.count)
        self.apply_mask(digest)
        self.phase(digest)
        for inverse in reversed(self.undo):
            inverse()
        return self.b.finish_circuit()


class RingPerCompression(KardashevCdkmOracle):
    """Every compression has its own ring, so no schedule is rewound: the paper's gate ledger."""

    SHARED_RING = False


def check_counts(builder: KardashevCdkmOracle, circuit: km.Circuit) -> None:
    """Checks the counts against the paper's Table 1 and against the circuit."""
    scale = 5 / TABLE_1['compressions']
    rewinds = 4 * 48 * 3 if builder.SHARED_RING else 0  # Additions the paper does not count.
    forward = builder.forward
    assert forward['add32'] - rewinds == scale * (TABLE_1['round_and_schedule_adders'] + TABLE_1['feed_forward_adders'])
    assert forward['boolean_toffolis'] == scale * TABLE_1['boolean_toffolis']
    # The backward pass repeats the forward one; the comparison is done and undone.
    count = builder.count
    assert count['add32'] == 2 * forward['add32'] and count['boolean_toffolis'] == 2 * forward['boolean_toffolis']
    assert count['add32_with_carry_out'] == 16
    toffolis = (2 * WORD - 3) * count['add32'] + (2 * WORD - 1) * count['add32_with_carry_out'] + count['boolean_toffolis']
    assert circuit.operation_statistics().num_toffoli_like == toffolis
    # What the paper's own formula gives for five compressions: 63 per addition, no rewinds.
    paper = round(2 * scale * TABLE_1['toffolis']) + 16 * (2 * WORD - 1)
    print(f'Forward pass: {forward["add32"]} Add32 ({rewinds} of them rewinds the paper does not count) and '
          f'{forward["boolean_toffolis"]} Boolean Toffolis; Table 1 scaled to five compressions has '
          f'{round(scale * (TABLE_1["round_and_schedule_adders"] + TABLE_1["feed_forward_adders"]))} and '
          f'{round(scale * TABLE_1["boolean_toffolis"])}.')
    print(f'Whole oracle: {toffolis} Toffolis. The paper\'s ledger scaled to five compressions, both '
          f'directions, plus the comparison: {paper}.')


def main(builder_type: type[KardashevCdkmOracle], script: str) -> None:
    """Builds, checks the counts and hashlib, and writes circuit.kmb.zst next to `script`."""
    built: list[KardashevCdkmOracle] = []

    def make() -> KardashevCdkmOracle:
        built.append(builder_type())
        return built[-1]

    circuits: list[km.Circuit] = []

    class Recording:
        def build(self) -> km.Circuit:
            circuits.append(make().build())
            return circuits[-1]

    baseline.main(Recording, script)
    check_counts(built[-1], circuits[-1])


if __name__ == '__main__':
    if '--ring-per-compression' in sys.argv:
        out = pathlib.Path(sys.argv[sys.argv.index('--ring-per-compression') + 1])
        out.mkdir(parents=True, exist_ok=True)
        main(RingPerCompression, str(out / 'build.py'))
    else:
        main(KardashevCdkmOracle, __file__)
