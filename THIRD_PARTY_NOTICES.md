# Jinkai visual-point GT navigation strategy

The candidate sampling and scoring in `executors/navigation/gt_navigation.py` are adapted
from https://github.com/dadwadw233/habitat-gs, branch `jinkai/harness`, commit
`0815cf234ee591bacd8017e9b1def4fac13e649b`, specifically
`tools/habitat_agent/oracle_local_nav/visual_point.py`.

The bounded projection, reachable-candidate selection, and feedback-navigation
design also refer to `oracle_local_nav/standoff.py` and
`src_python/habitat_sim/habitat_adapter_internal/mixins_navigation.py`.
Habitat's C++ navmesh and native greedy follower are not bundled. The project
provides an OmniGibson grid and kinematic follower adapter. See
`docs/gt_navigation.md` for the exact adaptation and validation boundary.

MIT License

Copyright (c) Meta Platforms, Inc. and its affiliates.

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.

## RoboHarness V2

The optional Astra RGB-D motor includes the upstream dynamic point tracker and the
icosahedral grasp-pose sampler from [RoboHarness at 69b8116](https://github.com/BinceQu/RoboHarness/tree/69b811646beaf6409194fc505ee70fb45e12da44/harness/v2/R1_pro/tools/util/geometry).
The stock R1 adapter supplies measured finger offsets, seven-axis kinematics and controller targets.
The upstream copyright and MIT license accompany the kernels in
`src/manipulation_agent/executors/_roboharness/LICENSE`.
