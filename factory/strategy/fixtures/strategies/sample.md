# Adaptive QS-Residual Stellarator Strategy

Optimize a quasisymmetry (QS) stellarator by refining the radial grid resolution and
mesh density while penalizing MHD-stability and curvature violations. The search uses an
L-BFGS gradient solver with an adaptive step schedule, escalating grid resolution only
once the aspect-ratio band stabilizes. Crossover candidates inherit the parent's iota
profile and mutate the triangularity sign to probe alternative QS residual minima.
