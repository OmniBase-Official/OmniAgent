"""Context-budget helpers shared by the ReAct orchestration."""

from openai.types.chat import ChatCompletionMessageParam

_ELIDED = "[earlier tool interaction omitted]"

#: Stands in for a reply the loop threw away for breaking format.
_DISCARDED_REPLY = "(this reply was discarded: it did not follow the required format)"

#: Marks the newest message when even that had to be cut back.
_CLIPPED = "\n[clipped to fit the context window]"

#: Characters per token. Crude on purpose: the point is to stay clear of the
#: limit, not to match the tokeniser, which we cannot run from here anyway.
_CHARS_PER_TOKEN = 4

#: Per-message overhead the chat format adds around the content.
_MESSAGE_OVERHEAD_TOKENS = 4


def _estimate_tokens(message: ChatCompletionMessageParam) -> int:
    content = message.get("content") or ""
    return len(str(content)) // _CHARS_PER_TOKEN + _MESSAGE_OVERHEAD_TOKENS


#: Stands in for a reply the loop threw away for breaking format. Short on
#: purpose: it has to carry no facts of its own.
_DISCARDED_REPLY = "(this reply was discarded: it did not follow the required format)"

#: Appended when one observation had to be shortened. Worded so it cannot be
#: mistaken for part of the tool's own output, and carrying no count of its
#: own: capped, a file read ended "34 of 258 lines shown" while the answer to
#: "how many lines does it have" sat 33 lines further up, so this note was
#: handing the model two wrong candidates at the moment it had to pick a
#: number. The full observation is in the log either way.
#:
#: It also has to say what cannot be concluded from it. Told only that output
#: was dropped, the model read agent.py three times, saw the capped head each
#: time, and answered that the word 'budget' is not used anywhere in the file
#: -- it is on the line that computes the context budget. Truncation that does
#: not carry its own consequence turns into a confident false negative.
OBSERVATION_CAPPED_NOTE = (
    "\n[observation capped: the rest of this output was not shown, so nothing here "
    "rules out what the hidden part contains. To decide whether something appears "
    "in a file, search the whole file instead of reading the start of it.]"
)


def cap_observation(observation: str, max_tokens: int) -> str:
    """Shorten one observation so it cannot crowd out the rest of the prompt.

    The budget trimmer only acts once the whole prompt exceeds the window. An
    observation can sit far below that and still dominate: asked for a line
    count, the fine-tune read the whole 257-line file, and that one observation
    took 71% of a 5,091-token prompt against a 16,384-token window. Nothing was
    over budget, so nothing was trimmed -- and the model then continued the
    file's text instead of the format. One empty reply, one Thought lifted
    verbatim from the file's own docstring, and a call to get_current_time that
    nobody had asked for, whose result reached the final answer.

    The head is kept, because that is where a tool puts the summary line that
    often answers the question on its own.
    """
    limit = max_tokens * _CHARS_PER_TOKEN
    if len(observation) <= limit:
        return observation

    lines = observation.splitlines()
    kept: list[str] = []
    used = 0
    for line in lines:
        if used + len(line) + 1 > limit:
            break
        kept.append(line)
        used += len(line) + 1

    if not kept:
        # One unbroken line: a minified file, or a long error. Cut it anyway.
        return observation[:limit] + OBSERVATION_CAPPED_NOTE

    return "\n".join(kept) + OBSERVATION_CAPPED_NOTE
