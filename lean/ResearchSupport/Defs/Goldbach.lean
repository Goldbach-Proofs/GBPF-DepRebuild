import Mathlib

namespace ResearchSupport.Defs.Goldbach

noncomputable section

/-- Logarithmic prime weight `w(k) = log k` on primes and `0` elsewhere. -/
def primeLogWeight (k : ℕ) : ℝ :=
  if Nat.Prime k then Real.log (k : ℝ) else 0

/-- Binary Goldbach prime-log convolution `∑_{p ≤ n} w(p) w(n - p)`. -/
def goldbachPrimeConv (n : ℕ) : ℝ :=
  Finset.sum (Finset.range (n + 1)) (fun p => primeLogWeight p * primeLogWeight (n - p))

/-- Binary von Mangoldt Goldbach convolution `∑_{p ≤ n} Λ(p) Λ(n - p)`. -/
def vonMangoldtConv (n : ℕ) : ℝ :=
  Finset.sum (Finset.range (n + 1))
    (fun p => ArithmeticFunction.vonMangoldt p * ArithmeticFunction.vonMangoldt (n - p))

/-- Standard additive character `e(t) = exp(2π i t)` on the unit circle. -/
def circlePhase (t : ℝ) : ℂ :=
  Complex.exp (((2 * Real.pi * t : ℝ) : ℂ) * Complex.I)

/-- Exponential sum `S(t) = ∑_{k ≤ n} w(k) e(k t)` for a weight `w : ℕ → ℝ`. -/
def expSum (n : ℕ) (w : ℕ → ℝ) (t : ℝ) : ℂ :=
  Finset.sum (Finset.range (n + 1)) (fun k => (w k : ℂ) * circlePhase ((k : ℝ) * t))

/-- Chebyshev prime-power sum `ψ(X; q, a)` along an arithmetic progression `k ≡ a (mod q)`. -/
def progressionVonMangoldtSum (q a X : ℕ) : ℝ :=
  Finset.sum ((Finset.range (X + 1)).filter (fun k => k % q = a % q))
    (fun k => ArithmeticFunction.vonMangoldt k)

/-- Generalized Riemann Hypothesis across all Dirichlet characters `χ mod Q` in the critical strip. -/
def DirichletGRH : Prop :=
  ∀ (Q : ℕ) [NeZero Q] (χ : DirichletCharacter ℂ Q) (s : ℂ),
    0 < s.re → s.re < 1 → DirichletCharacter.LFunction χ s = 0 → s.re = 1 / 2

end
end ResearchSupport.Defs.Goldbach
