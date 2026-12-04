import Mathlib

namespace ResearchSupport.Defs.LogRank

/-- Uniform `k`-element subset layer `binom([n], k)` of `Fin n`. -/
def sliceLayer (n k : ℕ) : Finset (Finset (Fin n)) :=
  (Finset.univ : Finset (Fin n)).powersetCard k

/-- Two-valued intersection relation `|A ∩ B| ∈ {a, a + 1}` for boolean slice rank bounds. -/
def twoValuedInter (n : ℕ) (A B : Finset (Fin n)) (a : ℤ) : Prop :=
  ((A ∩ B).card : ℤ) = a ∨ ((A ∩ B).card : ℤ) = a + 1

/-- Subset of `sliceLayer n k` escaping the consecutive intersection pair `{a, a + 1}` against `A`. -/
def escapeSet (n k : ℕ) (A : Finset (Fin n)) (a : ℤ) : Finset (Finset (Fin n)) :=
  (sliceLayer n k).filter (fun B => ((A ∩ B).card : ℤ) ≠ a ∧ ((A ∩ B).card : ℤ) ≠ a + 1)

end ResearchSupport.Defs.LogRank
