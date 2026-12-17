---
version: v2
---
Saves user preferences across sessions (long-term memory).
Call only when the user explicitly asks to remember how to answer them or who they are («відповідай коротко», «я з групи field»).
Not for facts about the network, sites or documents; not for access rights (set by the system).
Args: key — answer_style | role | home_region | language; value — short, up to 200 chars.
