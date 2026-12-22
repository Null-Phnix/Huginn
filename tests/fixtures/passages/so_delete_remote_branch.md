# How do I delete a Git branch locally and remotely?

Failed Attempts to Delete a Remote Branch:

```
$ git branch -d remotes/origin/bugfix
error: branch 'remotes/origin/bugfix' not found.

$ git branch -d origin/bugfix
error: branch 'origin/bugfix' not found.

$ git branch -rd origin/bugfix
Deleted remote branch origin/bugfix (was 2a14ef7).

$ git push
Everything up-to-date

$ git pull
From github.com:gituser/gitproject

* [new branch] bugfix -> origin/bugfix
Already up-to-date.
```

How do I properly delete the `remotes/origin/bugfix` branch both locally and remotely?

## Answer (26939 votes, accepted)

# Executive Summary

```
git push -d <remote_name> <branchname>   # Delete remote
git branch -d <branchname>               # Delete local
```

**Note:** In most cases, `<remote_name>` will be `origin`.

# Delete Local Branch

To delete the ***local*** branch, use one of the following:

```
git branch -d <branch_name>
git branch -D <branch_name>
```

- The `-d` option is an alias for `--delete`, which only deletes the branch if it has already been fully merged in its upstream branch.
- The `-D` option is an alias for `--delete --force`, which deletes the branch "irrespective of its merged status." [Source: `man git-branch`]
- As of [Git v2.3](https://github.com/git/git/blob/master/Documentation/RelNotes/2.3.0.txt), `git branch -d` (delete) learned to honor the `-f` (force) flag.
- You will receive an error if you try to delete the currently selected branch.

# Delete Remote Branch

As of [Git v1.7.0](https://github.com/gitster/git/blob/master/Documentation/RelNotes/1.7.0.txt), you can delete a ***remote*** branch using

```
$ git push <remote_name> --delete <branch_name>
```

which might be easier to remember than

```
$ git push <remote_name> :<branch_name>
```

which was added in [Git v1.5.0](https://github.com/gitster/git/blob/master/Documentation/RelNotes/1.5.0.txt) "to delete a remote branch or a tag."

Starting with [Git v2.8.0](https://github.com/git/git/blob/master/Documentation/RelNotes/2.8.0.txt), you can also use `git push` with the `-d` option as an alias for `--delete`. Therefore, the version of Git you have installed will dictate whether you need to use the easier or harder syntax.

## Delete Remote Branch [Original Answer from 5-Jan-2010]

From Chapter 3 of [*Pro Git*](http://git-scm.com/book/en/Git-Branching-Remote-Branches) by Scott Chacon:

> ### Deleting Remote Branches
>
> Suppose you’re done with a remote branch — say, you and your collaborators are finished with a feature and have merged it into your remote’s main branch (or whatever branch your stable code-line is in). You can delete a remote branch using the rather obtuse syntax `git push [remotename] :[branch]`. If you want to delete your `serverfix` branch from the server, you run the following:
>
> ```
> $ git push origin :serverfix
> To git@github.com:schacon/simplegit.git
>  - [deleted]         serverfix
> ```
>
> Boom. No more branches on your server. You may want to dog-ear this page, because you’ll need that command, and you’ll likely forget the syntax. A way to remember this command is by recalling the `git push [remotename] [localbranch]:[remotebranch]` syntax that we went over a bit earlier. If you leave off the `[localbranch]` portion, then you’re basically saying, “Take nothing on my side and make it be `[remotebranch]`.”

I ran `git push origin :bugfix`, and it worked beautifully. Scott Chacon was right—I will want to [dog-ear](http://en.wiktionary.org/wiki/dogear#Verb) that page (or virtually dog ear-by answering this on Stack Overflow).

# Fetch changes

Finally, execute the following on other machines to propagate changes:

```
# Fetch changes from all remotes and locally delete 
# remote deleted branches/tags etc
# --prune will do the job :-;
git fetch --all --prune
```

## Answer (3812 votes)

[Matthew’s answer](https://stackoverflow.com/a/2003515/2637261) is great for removing *remote* branches, and I also appreciate the explanation, but to make a simple distinction between the two commands:

- To remove a **local branch** from your machine: `git branch -d {local_branch}` Use -D instead of -d to force deletion without checking the merged status.
- To remove a **remote branch** from the server: `git push origin -d {remote_branch}`.

Reference: *[Git: Delete a branch (local or remote)](https://makandracards.com/makandra/621-git-delete-a-branch-local-or-remote)*.

## Answer (2859 votes)

## The *short answers*

If you want more detailed explanations of the following commands, then see the long answers in the next section.

### Deleting a remote branch

```
git push origin --delete <branch>  # Git version 1.7.0 or newer
git push origin -d <branch>        # Shorter version (Git 1.7.0 or newer)
git push origin :<branch>          # Git versions older than 1.7.0
```

### Deleting a local branch

```
git branch --delete <branch>
git branch -d <branch> # Shorter version
git branch -D <branch> # Force-delete un-merged branches
```

### Deleting a local remote-tracking branch

```
git branch --delete --remotes <remote>/<branch>
git branch -dr <remote>/<branch> # Shorter

git fetch <remote> --prune # Delete multiple obsolete remote-tracking branches
git fetch <remote> -p      # Shorter
```

---

## The *long answer*: there are three different branches to delete!

When you're dealing with deleting branches both locally and remotely, keep in mind that **there are three different branches involved**:

1. The local branch `X`.
2. The remote origin branch `X`.
3. The local remote-tracking branch `origin/X` that tracks the remote branch `X`.

![Visualization of three branches](https://i.sstatic.net/NLAqw.png)

The original poster used:

```
git branch -rd origin/bugfix
```

Which only deleted his **local remote-tracking branch** `origin/bugfix`, and not the actual remote branch `bugfix` on `origin`.

![Diagram 2](https://i.sstatic.net/iCOnz.png)

**To delete that actual remote branch**, you need

```
git push origin --delete bugfix
```

![Diagram 3](https://i.sstatic.net/6Z3GY.png)

### Additional details

The following sections describe additional details to consider when deleting your remote and remote-tracking branches.

## Pushing to delete remote branches also removes remote-tracking branches

Note that deleting the remote branch `X` from the command line using a `git push` **will also remove the local remote-tracking branch** `origin/X`, so it is not necessary to prune the obsolete remote-tracking branch with `git fetch --prune` or `git fetch -p`. However, it wouldn't hurt if you did it anyway.

You can verify that the remote-tracking branch `origin/X` was also deleted by running the following:

```
# View just remote-tracking branches
git branch --remotes
git branch -r

# View both strictly local as well as remote-tracking branches
git branch --all
git branch -a
```

## Pruning the obsolete local remote-tracking branch origin/X

If you didn't delete your remote branch `X` from the command line (like above), then your local repository will still contain (a now obsolete) remote-tracking branch `origin/X`. This can happen if you deleted a remote branch directly through GitHub's web interface, for example.

A typical way to remove these obsolete remote-tracking branches (since Git version 1.6.6) is to simply run `git fetch` with the `--prune` or shorter `-p`. **Note that this removes all obsolete local remote-tracking branches for any remote branches that no longer exist on the remote**:

```
git fetch origin --prune
git fetch origin -p # Shorter
```

Here is the relevant quote from the [1.6.6 release notes](https://github.com/git/git/blob/v2.0.0/Documentation/RelNotes/1.6.6.txt#L162-L166) (emphasis mine):

> **"git fetch" learned** `--all` and `--multiple` options, to run fetch from
> many repositories, and **`--prune` option to remove remote tracking
> branches that went stale.** These make "git remote update" and "git
> remote prune" less necessary (there is no plan to remove "remote
> update" nor "remote prune", though).

### Alternative to above automatic pruning for obsolete remote-tracking branches

Alternatively, instead of pruning your obsolete local remote-tracking branches through `git fetch -p`, *you can avoid making the extra network operation* by just manually removing the branch(es) with the `--remotes` or `-r` flags:

```
git branch --delete --remotes origin/X
git branch -dr origin/X # Shorter
```

## See Also

- [git-branch(1) Manual Page](https://jk.gs/git-branch.html).
- [git-fetch(1) Manual Page](https://jk.gs/git-fetch.html).
- [Pro Git § 3.5 Git Branching - Remote Branches](https://git-scm.com/book/en/Git-Branching-Remote-Branches).

## Answer (1732 votes)

### Steps for deleting a branch:

For deleting the **remote branch:**

```
git push origin --delete <your_branch>
```

For deleting the **local branch**, you have **three ways**:

```
1: git branch -D <branch_name>

2: git branch --delete --force <branch_name>  # Same as -D

3: git branch --delete  <branch_name>         # Error on unmerge
```

**Explain:** OK, just explain what's going on here!

Simply do `git push origin --delete` to **delete your remote branch *only***, add the name of the branch at the end and this will delete and **push it to remote** at the same time...

Also, `git branch -D`, which simply delete the local branch ***only***!...

`-D` stands for `--delete --force` which will delete the branch even it's not merged (force delete), but you can also use `-d` which stands for `--delete` which throw an error respective of the branch merge status...

I also create the **image below** to show the steps:

[![Delete a remote and local branch in git](https://i.sstatic.net/AKWYx.jpg)](https://i.sstatic.net/AKWYx.jpg)

## Answer (950 votes)

You can also use the following to delete the remote branch

```
git push --delete origin serverfix
```

Which does the same thing as

```
git push origin :serverfix
```

But it may be easier to remember.