# Target docs and numerical shortcuts

## What to look up, and where

Use current official documentation at the version you will run, through a documentation tool if one is available. Forum answers and memory are leads, not sources.

| Target | Look for |
|---|---|
| Accelerator (GPU, TPU, other) | Supported precisions and their real speed, memory sizes and layout, matrix unit rules, denormal handling, which operations are not deterministic |
| Compiler or framework (XLA, CUDA, LLVM and so on) | Default precision, fusion and reordering of floating-point operations, fast-math flags, determinism flags, compile caching, what forces a recompile |
| Language (Rust, C++, Julia and so on) | Integer overflow, rounding, division and remainder of negative numbers, array order, threading model |
| Packages | Default options, algorithm used, tolerance and iteration defaults, changes between versions, known issues |

Common causes of a mismatch are worth checking on both sides: default data type, random number algorithm, axis order, sorting stability, handling of ties and missing values, and reductions done in a different order.

If the documentation does not settle a point, write a small probe, run it on the real device and record the output. If the probe computes what the port will compute, commit the tolerances first. Read the source if the package is open. In a clean-room port this never includes the reference itself.

## Numerical shortcuts

The well-known example is the fast inverse square root from the *Quake III Arena* source: it reinterprets the bits of a 32-bit float as an integer, computes a first guess with a "magic" constant, and improves it with one Newton step. It was a good trade on the processors of its time. Many current processors have an instruction for this job that may be faster, more accurate or both, which is the reason to evaluate a shortcut and not simply adopt it. The original way of reinterpreting the bits is also undefined behaviour in C.

Other families: table lookup, polynomial or rational approximation, lower precision for part of the work, and approximate hardware instructions.

**Before looking for one,** profile at realistic sizes. If the operation is a small share of the time, stop.

**Look it up:** the original source, a published error analysis, and whether the target already offers it as a documented operation. Check the licence before copying code.

**Then evaluate it, and record each answer in the plan:**

1. **Need:** what share of the time does the operation take, and what is the best possible gain overall?
2. **Alternatives:** is the plain operation, or the hardware's own approximate one, already as fast on this device?
3. **Error:** the largest and typical error over the full input range that will occur, including zero, negative, very small, very large, infinite and missing values.
4. **Effect:** does that error stay within the agreed tolerance in the **final** result, and does it build up over iterations?
5. **Assumptions:** number format, byte order, rounding mode. Does the compiler keep the trick, or rewrite it? Does it still allow vectorising and, if needed, gradients?
6. **Measured gain:** in the whole task, on the real device.

Keep the plain version beside it, behind a switch, as the reference for tests. Report results with and without the shortcut. If the shortcut makes the result deliberately different, tell the user and declare the comparison as approximate.
