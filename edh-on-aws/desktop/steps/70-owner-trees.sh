# shellcheck shell=bash
# s70-owner-trees (always): the desktop owner owns the Isaac Sim and Isaac Lab trees that /opt/isaacsim/current and
# /opt/isaaclab/current point to, so Kit and Isaac Lab can write the data and settings they keep inside them (Kit's
# kit/data, user.config.json for example) and the owner can change them. /opt/isaacsim, /opt/isaaclab and the current
# links stay root's, so only root switches versions; nothing in the trees is writable by others or setuid.
# Trust model: the owner has full control of their own desktop. PAI's later installs run code from these trees (as
# pai-installer, pai-smoke and root's file operations), so an owner can influence root on that desktop; treat every
# desktop owner as an administrator of their desktop. Images are different: they are made for other people, so an
# image builder and a desktop that image-prepare prepared for a bake keep root's trees, and image-generalize refuses
# trees that someone else owns. Runs on every install and changes only a current tree that the owner does not own
# yet: one a stage has just built (root's) or one from an image.
pai_enter
if [[ $PAI_ON != desktop || -f $PAI_STATE/image-prepared.json ]]; then
  say "No desktop owner: the Isaac trees stay root-owned"
  exit 0
fi
pai_owner_ids
for link in "$PAI_ROOT/opt/isaacsim/current" "$PAI_ROOT/opt/isaaclab/current"; do
  [[ -L $link ]] || continue
  tree=$(readlink -f "$link")
  [[ $tree == "${link%/current}"/* && -d $tree ]] || die "$link points outside its folder"
  if [[ -z $(find "$tree" -xdev \( ! -user "$PAI_UID" -o -perm -o+w -o -perm /6000 \) ! -type l -print -quit) ]]; then
    say "$tree: owned by $PAI_OWNER"
    continue
  fi
  # Root takes the tree first (modes and setuid bits), then chown -R, which never follows links, hands it over.
  pai_tree_root "$tree"
  chown -R "$PAI_UID:$PAI_GID" "$tree"
  say "$tree: handed to $PAI_OWNER"
done
