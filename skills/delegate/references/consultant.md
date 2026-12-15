# Consultant

In Claude, dispatch `claudius:consultant-deep-thought`; other hosts use a read-only worker on their strongest model.

1. **Triggers**: the coordinator consults, on its own or a worker's request, only when:
   a. a diagnosis is stuck: two hypotheses refuted, or no reproduction after `bug-investigation`;
   b. a design trade-off has no clear winner after the architecture pass;
   c. agents, reviewers or sources give conflicting evidence;
   d. author and reviewer still dispute a finding after one exchange;
   e. a tier-S task failed at `xhigh`, before parking it.
   Never for routine tasks or tasks that merely feel important.
2. **Packet**: the coordinator prepares a bounded `delegate` § Context Preparation packet plus the exact question and the decision it feeds, what was tried and ruled out with evidence, and the constraints.
3. **Dispatch**: Model and effort per [delegate § Models](../SKILL.md#models). Read-only: no edits, builds, shell or long tasks. It messages only the coordinator that asked.
4. **Answer** once: recommendation, reasoning, confidence, and what would falsify it.
5. **Use**: verify the answer against live code and evidence before acting; note question, answer and outcome in tracking only if the outcome changes later work, together with that work. One consult per question; a repeat needs new evidence.
