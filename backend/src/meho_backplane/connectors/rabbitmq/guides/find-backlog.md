---
id: rabbitmq.queue.find-backlog
title: Find out why messages pile up or do not arrive
when_to_use: A queue grows, a consumer gets nothing, publishers hang, or messages do not reach the other site.
applies_to:
  - connector: rabbitmq
    versions: "*"
operations:
  - rabbitmq.overview
  - rabbitmq.nodes
  - rabbitmq.queues
  - rabbitmq.consumers
  - rabbitmq.connections
  - rabbitmq.channels
  - rabbitmq.bindings
  - rabbitmq.policies
  - rabbitmq.shovel_status
  - rabbitmq.federation_links
  - rabbitmq.request
---
All steps only read. This connector cannot purge a queue, close a connection
or change a policy: report what a person must do.

## Steps

1. **Check the nodes.** Call `rabbitmq.overview`, then `rabbitmq.nodes`. Every
   node needs `running: true`. `mem_alarm` or `disk_free_alarm` on one node
   stops the publishers of the whole cluster. Fix that first.
2. **Find the queue.** Call `rabbitmq.queues` with the `vhost`. Read
   `messages_ready`, `messages_unacknowledged`, `consumers` and `state`.
3. **Follow what you see** in the table.

| What you see | What to check next |
|---|---|
| `consumers` is 0 | `rabbitmq.connections`: is the application connected, with the right user and `vhost`? |
| `messages_ready` grows, consumers exist | The consumers are too slow or too few. `rabbitmq.consumers`: `active` and `prefetch_count`. |
| `messages_unacknowledged` is high | Consumers take messages and do not confirm them. `rabbitmq.channels` names the connection. |
| Queue is empty, messages are missing | `rabbitmq.bindings`: is there a way from the exchange to the queue, with the right `routing_key`? Then `rabbitmq.policies`: a `message-ttl` or `max-length` drops messages. |
| Connection `state` is `blocked` or `blocking` | An alarm of step 1. |
| Messages do not reach the other site | `rabbitmq.shovel_status` (`state`) and `rabbitmq.federation_links` (`status`): both must be `running`. |

4. **Read again** after a minute. One read shows a size, not whether the
   queue grows.

## What goes wrong often

- A long list comes as a link to the stored result. Sort and filter all of it
  with `result_query`. The sample can miss the full queue.
- The same queue name can exist in more than one `vhost`. Always compare
  both. Pass the default one as `/`.
- A missing number is unknown, not 0. The broker leaves a field out when it
  does not collect it or when the node of the queue is down.
- The login sees only what its RabbitMQ user tag allows: `monitoring` for
  steps 1 to 3, `policymaker` for `rabbitmq.policies`.
- An error from `rabbitmq.shovel_status` or `rabbitmq.federation_links` can
  mean that the plugin is off. It does not mean that there are no links.
- Do not use `rabbitmq.request` for these reads. It waits for approval, and
  some of its paths change the broker.
