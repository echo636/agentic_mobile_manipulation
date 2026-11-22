---
name: failure-recovery
description: Diagnose failed actions and choose a concrete recovery while preserving task progress.
---
# Recover from feedback

Inspect the error and returned RGB. Failure may still move or release objects. Distinguish what the feedback reports from hypotheses about identity, access, hand state, geometry or tool readiness.

Choose an alternative that addresses the cause:

- Wrong, obscured or fixed target: inspect all current views; select an exposed part of the intended object. Change viewpoint if none shows it reliably.
- Stale image/revision: use the newest observation and reselect.
- Occupied hand or closed access: stage the held item safely, then open the required access.
- Placement sampling failure: inspect clearance and the object's extent; try another point on the intended surface or another task-valid destination.
- Blocked travel or `local_adjustment_blocked/exhausted`: reassess target, access and approach. If RGB shows a movable obstruction, make clearing it a prerequisite: stage the held item, relocate the obstruction safely, then retry. A relation required only at task completion may be temporarily broken; reopen its goal and restore it before finishing. Preserve constraints required throughout execution. Tiny navigation corrections do not clear an obstruction or fix an incompatible relation.
- `navigation_invalid_start`: report the base-executor limitation; changing destinations cannot fix it. For `navigation_stalled`, try one materially different route or viewpoint before reassessing.

A processed navigation can still leave you on the same side of a passage. Compare the threshold and nearby landmarks before and after the move. A turn can change the picture while the threshold stays ahead. If a frame keeps enclosing the distant floor, stop picking points within that frame. Glass may be in the way. From any current view, select exposed floor to one side or behind you for a different line of sight. Look for a gap with continuous floor or a movable door you can open. Cross through the visible gap and check that the frame is now beside or behind you. If the view shows a fixed barrier, follow accessible floor to another opening.

Never repeat an unchanged failed action more than once. After two failed alternatives, reconsider the cause. Mark a blocked subgoal honestly and continue independent useful work. Finish blocked when no supported path remains; retain the original required result.

Track the change you needed after each repeated access. If opening and closing restore the same two views, compare the open view with the preceding open view and locate the item or free space you were seeking. Obtain a different line of sight or revise the plan when the pair yields no new evidence.
