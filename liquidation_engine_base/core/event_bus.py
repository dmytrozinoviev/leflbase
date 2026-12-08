from collections import defaultdict
from queue import Queue

subscribers = defaultdict(list)


def subscribe(event_type):
    """
    Worker subscribes to event type.
    Returns its own queue.
    """

    q = Queue()
    subscribers[event_type].append(q)
    return q


def publish(event):

    event_type = event["type"]

    if event_type not in subscribers:
        return

    for q in subscribers[event_type]:
        q.put(event)