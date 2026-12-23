# Fair benchmarking for a port

A benchmark answers one question. Write the question first: "How long does one user-visible task take?" and "How fast is this kernel?" need different benchmarks, and an answer to one is not evidence for the other.

## Questions to settle before timing anything

**The same work**
- Do both sides compute the same result, to the agreed tolerance, in the timed configuration?
- Same inputs, sizes, precision, iteration counts and stopping rule?
- Does either side do extra work, such as logging, checks, file writes or unused outputs?

**A fair chance for the reference**
- Is it built and configured as its authors recommend (compiler flags, threads, libraries, batch size)?
- Did both sides get similar tuning effort? Record what was tried on each.
- Is it the current version, and is it what people really use?

**Comparable hardware**
- Pin the number of threads on both sides, or report single-thread and all-thread results separately. A compiler that uses every core against a library that uses one can look like a large speed-up.
- A GPU against one CPU core mostly measures the hardware. If the devices differ, say so in the headline, and add a comparison on the same device or a normalised one (cost, power or whole node).
- Was the machine otherwise idle? Record the device model, driver and library versions, and check that the intended device was really used.

**What the clock covers**
- Compilation, warm-up, data loading and transfers to and from the device: report them separately, and say which are in the headline number.
- Accelerators often return before the work is finished. Wait for the result before stopping the clock (in JAX, `block_until_ready()`).
- Use realistic sizes. Results at small sizes often do not carry over to large ones; show how time changes with size.

**Variation**
- Repeat, alternate the order of the two sides, and report the spread as well as a typical value.
- Decide the number of repeats and how outliers are handled beforehand.
- If there is no earlier baseline run, time the reference in the same run and say so in the sidecar.

## Reporting

- Give absolute times beside any ratio.
- Include the cases where the port is slower or no better.
- Give memory use if it differs enough to matter.
- Time components separately when a claim is about them. If a component is timed only as part of the whole, do not claim a speed-up for it.

## The two arguments

Put both in the port plan, and give them to the adversarial reviewer:

1. **Why this is fair:** the answers above, with evidence.
2. **Why it might not be:** every point you could not settle, which side it favours, and how large the effect could be. "None" is rarely true.

If a point could reverse the conclusion, measure it before reporting.
