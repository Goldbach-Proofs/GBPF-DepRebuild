import Mathlib

namespace ResearchSupport.Defs.QuadraticPrimes

noncomputable section

/-- Number of residue classes `r mod q` solving `r^2 + 1 ≡ 0 (mod q)`. -/
def quadRootsCount (q : ℕ) : ℕ :=
  ((Finset.range q).filter (fun r => q ∣ r ^ 2 + 1)).card

/-- Prime-power logarithmic weight `v_p(n^2 + 1) log p` in Hooley/Iwaniec dispersion sums. -/
def quadFactorWeight (n p : ℕ) : ℝ :=
  (((n ^ 2 + 1).factorization p : ℕ) : ℝ) * Real.log (p : ℝ)

/-- Half-open dyadic interval `(x, 2x]` of natural numbers. -/
def dyadicInterval (x : ℕ) : Finset ℕ :=
  Finset.Ioc x (2 * x)

end
end ResearchSupport.Defs.QuadraticPrimes
