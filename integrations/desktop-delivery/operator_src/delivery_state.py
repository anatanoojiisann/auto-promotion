"""Legal transitions. Only the publisher's atomic intent can enter receipt_only."""

from statemachine import State, StateMachine

ENGINE = "dbos-delivery-v1"
PENDING = {"waiting", "checking", "receipt_only"}


class Item(StateMachine):
    waiting = State(initial=True)
    checking = State()
    receipt_only = State()
    confirmed = State(final=True)
    unknown = State(final=True)
    pending_admin_approval = State(final=True)
    blocked = State(final=True)
    held = State(final=True)

    wait = waiting.to.itself() | checking.to(waiting)
    inspect = waiting.to(checking) | checking.to.itself()
    commit_intent = checking.to(receipt_only)
    poll = receipt_only.to.itself()
    confirm = receipt_only.to(confirmed)
    uncertain = receipt_only.to(unknown)
    moderated = receipt_only.to(pending_admin_approval)
    block = waiting.to(blocked) | checking.to(blocked) | receipt_only.to(blocked)
    hold = waiting.to(held) | checking.to(held)


class Batch(StateMachine):
    running = State(initial=True)
    paused = State()
    interrupted = State()
    suspended = State(final=True)
    stopped = State(final=True)
    confirmed = State(final=True)
    needs_review = State(final=True)

    pause = running.to(paused)
    interrupt = running.to(interrupted)
    suspend = running.to(suspended)
    cancel = running.to(stopped) | paused.to(stopped) | interrupted.to(stopped)
    resume = interrupted.to(running) | paused.to(running) | running.to.itself()
    finish = running.to(confirmed)
    review = running.to(needs_review)


EVENTS = dict(
    waiting="wait",
    checking="inspect",
    receipt_only="poll",
    confirmed="confirm",
    unknown="uncertain",
    pending_admin_approval="moderated",
    blocked="block",
    held="hold",
)
BATCH_EVENTS = dict(
    running="resume",
    stopped="cancel",
    interrupted="interrupt",
    paused="pause",
    suspended="suspend",
    confirmed="finish",
    needs_review="review",
)


def advance(run, destination, task=None, *, intent=False, **data):
    if task is None:
        sm = Batch(start_value=run["state"])
        sm.send(BATCH_EVENTS[destination])
        run["state"] = sm.current_state_value
        return
    sm = Item(start_value=run["tasks"][task]["state"])
    if intent and destination != "receipt_only":
        raise ValueError("Intent must lead to receipt verification")
    sm.send("commit_intent" if intent else EVENTS[destination])
    run["tasks"][task] = dict(state=sm.current_state_value, **data)
