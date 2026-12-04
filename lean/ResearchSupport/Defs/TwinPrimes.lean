import Mathlib

namespace ResearchSupport.Defs.TwinPrimes

noncomputable section

/-- Short dyadic window `(X, 51X/50)` used in twin-prime correlation decompositions. -/
def shortWindow (X : ℕ) : Finset ℕ :=
  (Finset.range (2 * X + 1)).filter (fun n => X < n ∧ 50 * n < 51 * X)

/-- Shifted von Mangoldt correlation weight `Λ(n) Λ(n + 2)`. -/
def twinVonMangoldt (n : ℕ) : ℝ :=
  ArithmeticFunction.vonMangoldt n * ArithmeticFunction.vonMangoldt (n + 2)

/-- Indicator proposition that `(n, n + 2)` is a twin prime pair. -/
def twinPrimePair (n : ℕ) : Prop :=
  n.Prime ∧ (n + 2).Prime

/-- Normalized twin-prime von Mangoldt mass over `shortWindow X`. -/
def windowMass (X : ℕ) : ℝ :=
  (shortWindow X).sum twinVonMangoldt / (X : ℝ)

end
end ResearchSupport.Defs.TwinPrimes
