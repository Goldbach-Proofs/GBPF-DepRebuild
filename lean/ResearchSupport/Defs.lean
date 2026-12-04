import ResearchSupport.Defs.Goldbach
import ResearchSupport.Defs.JoshiAbc
import ResearchSupport.Defs.LiLiu
import ResearchSupport.Defs.LogRank
import ResearchSupport.Defs.QuadraticPrimes
import ResearchSupport.Defs.TwinPrimes

/-!
# Shared definitions for the proof checker

The checker imports Mathlib and this module when elaborating a recorded statement.
Keep this module path available to the checker and to existing imports, and ensure
every submodule under `ResearchSupport/Defs/` is imported here.
-/
