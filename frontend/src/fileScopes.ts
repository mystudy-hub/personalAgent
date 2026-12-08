export function listParentDirectories(files: string[]): string[] {
  const directories = new Set<string>();
  for (const file of files) {
    const parts = file.split("/");
    for (let depth = 1; depth < parts.length; depth += 1) {
      directories.add(parts.slice(0, depth).join("/") + "/");
    }
  }
  return [...directories].sort();
}
