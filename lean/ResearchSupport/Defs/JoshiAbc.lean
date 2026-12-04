import Mathlib

namespace ResearchSupport.Defs.JoshiAbc

noncomputable section

/-- Non-Archimedean bilateral Jacobi theta series `∑_{n ∈ ℤ} q^{n(n+1)/2} u^{2n+1}`. -/
def theta (K : Type) [NontriviallyNormedField K] [CompleteSpace K] [IsUltrametricDist K]
    (q u : K) : K :=
  ∑' n : ℤ, q ^ (n * (n + 1) / 2) * u ^ (2 * n + 1)

/-- Shifted quadratic valuation exponent `n(n+1)/2 + (2n+1)j/(2l)` for one-label theta ratios. -/
def thetaExponent (l j : ℚ) (n : ℤ) : ℚ :=
  (n : ℚ) * (n + 1) / 2 + (2 * (n : ℚ) + 1) * j / (2 * l)

/-- Normalized p-adic convergence radius factor (`4` at `p = 2` and `p` at odd primes). -/
def padicScale (p : ℕ) [Fact p.Prime] : Padic p :=
  if p = 2 then 4 else (p : Padic p)

/-- Scaled p-adic logarithm power series `τ_p(x)` on the unit disc. -/
def padicTau (p : ℕ) [Fact p.Prime] (x : Padic p) : Padic p :=
  (∑' k : ℕ, (-1 : Padic p) ^ k * (padicScale p * x) ^ (k + 1) / ((k + 1 : ℕ) : Padic p)) / padicScale p

end
end ResearchSupport.Defs.JoshiAbc
