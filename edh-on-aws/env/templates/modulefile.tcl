#%Module1.0
##
## @PAI_MODULE@/@PAI_VERSION@: written by `pai edh env sync` (Physical AI Toolchain). Do not edit; sync again.
## Works with Environment Modules and Lmod. The environment for this desktop's platform is chosen at load time.
##
set pai_root       {@PAI_ROOT@}
set pai_version    {@PAI_VERSION@}
set pai_env        {@PAI_ENV@}
set pai_os_release {/etc/os-release}

proc ModulesHelp {} {
    puts stderr "@PAI_DESCRIPTION@, version @PAI_VERSION@."
    puts stderr "Installed for each desktop platform by a PAI maintainer with: pai edh env sync"
}
module-whatis "@PAI_DESCRIPTION@ (@PAI_VERSION@)"
conflict @PAI_MODULE@

# Platform tag <ID><VERSION_ID>-<machine> from /etc/os-release, for example ubuntu22.04-x86_64. An environment
# built on a conda Python (conda-<machine>) serves every platform of that machine type.
set pai_id ""
set pai_ver ""
if {[file readable $pai_os_release]} {
    set pai_fh [open $pai_os_release r]
    while {[gets $pai_fh pai_line] >= 0} {
        if {[regexp {^ID="?([A-Za-z0-9._-]*)"?$} $pai_line -> pai_value]} { set pai_id $pai_value }
        if {[regexp {^VERSION_ID="?([A-Za-z0-9._-]*)"?$} $pai_line -> pai_value]} { set pai_ver $pai_value }
    }
    close $pai_fh
}
set pai_machine $::tcl_platform(machine)
if {$pai_machine eq "amd64"} { set pai_machine x86_64 }
if {$pai_machine eq "arm64"} { set pai_machine aarch64 }
set pai_platform "$pai_id$pai_ver-$pai_machine"
# An environment counts once its manifest exists: `pai edh env sync` writes the manifest last.
set pai_prefix ""
foreach pai_candidate [list "$pai_root/$pai_version/$pai_platform" "$pai_root/$pai_version/conda-$pai_machine"] {
    if {[file exists "$pai_candidate/manifest.json"] && [file exists "$pai_candidate/envs/$pai_env/bin/python"]} {
        set pai_prefix $pai_candidate
        break
    }
}
if {$pai_prefix eq ""} {
    if {[module-info mode load]} {
        error "@PAI_MODULE@ $pai_version is not installed for $pai_platform. Ask a PAI maintainer to run 'pai edh env sync' on a $pai_platform desktop, or load another version (module avail @PAI_MODULE@)."
    }
    set pai_prefix "$pai_root/$pai_version/$pai_platform"
}

setenv       PAI_ENV_ROOT              $pai_root
setenv       PAI_ENV_VERSION           $pai_version
setenv       PAI_ENV_PREFIX            $pai_prefix
setenv       VIRTUAL_ENV               "$pai_prefix/envs/$pai_env"
prepend-path PATH                      "$pai_prefix/envs/$pai_env/bin"
