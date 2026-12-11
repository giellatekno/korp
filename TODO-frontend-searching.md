korp-frontend:
On the "extended" search pane on the, there are various
structural attributes we don't want to be able to search for explicitly.
Author for example, we don't want to be able to search specifically
for texts by a single author. Also the metadata fields like sentence
count, token count are not something we need to be able to search by.
Even more also: When searching for time periods, the "time to" and
"time from" are talking about time of day, and is not needed at all,
and I suspect that in a lot of metadata it is just set to
000000-235959 anyways. Then, usually researchers are just interested
in searching by year, so it would be nice if that was an option,
rather than the full date. I don't know if this falls under the korp-frontend
team to look at, but even when I select "date from" now, I just see a text field, with the standard "is",
"starts with", etc - where a proper date picker (or just year picker) would have been a lot more reasonable.
