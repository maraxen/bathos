# Principles

## Compare against something trivial

Without a trivial baseline you cannot tell a good signal from an easy task. If "flag every long
line" does almost as well as your rule, the rule has not earned its complexity.

## Keep the held-out set unread

Each time you score a set and then change the signal, the set gives you information, and it
becomes less of a test. That is why the loop has three sets and counts the uses of the second
one. If you read a held-out case to understand a failure, move its whole group to the development
set and say so in the ledger.

Fix the smallest gain that counts before the run. A gain of one or two cases, on a set that you
have used several times, can be noise. That number is a convention unless you derive it from the
spread between groups.

## Split and count by independent group

Lines from one machine, or pages from one author, are not independent. Put a whole group in one
set. When you give an uncertainty, resample groups, not single cases. With few groups, report what
happened in each group and do not claim a general effect.

## One change per cycle

With two changes you cannot say which one did the work, and one can hide harm from the other.
Score each change alone on the baseline and added to the current signal: a change that helps alone
can add nothing, or do harm, on top of changes you already kept.

## Read failures per group

Report the worst group next to the total. A change that helps overall and breaks one group is a
different result from a change that helps every group a little.

## Bug before tuning

Do not add a special case that hides wrong input, a wrong label or a parsing error. Fix the cause,
then find which earlier results used the broken code and run them again. Do not rely on
`bth blast-radius assess` alone: it does not see which modules a script imports.

## Hand-set numbers are choices you fitted

A threshold that you picked after looking at cases was fitted, even though no optimiser chose it.
List every such number, where it came from, and how many values you tried. Never call a signal
"parameter free" when it has hand-picked cut-offs.

## Match strictness to the cost of an error

If a wrong flag does real harm (a line is deleted), use a narrow rule that misses some cases. If a
wrong flag only asks a person to look, a broader rule is fine. Decide which one you are building,
and do not let the second kind drive an action that only the first kind is safe for.

## Controls show that the instrument works

A positive control is a case the signal must catch. A negative control is a case it must leave
alone. Choose controls that the current signal already passes: a case that it does not handle yet
is a target, not a control. If a control fails, the run says nothing about your idea: repair the signal or the script,
and run again.

## Remember what failed

Write down why each dropped idea failed, and under which condition it would be worth another try.
Otherwise a later session tests it again.

## Have someone else check before you stop

Ask a person or an agent that did not build the signal to check the numbers against the run
records and to argue that you stopped too early, or too late. See the **bathos-step-back** skill.
