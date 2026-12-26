from worker.executors.compatible import CompatibleExecutor, ExecutionError


class PodmanExecutor(CompatibleExecutor):
    """Use Libpod where Docker compatibility loses policy information."""
    engine = 'podman'

    async def create_container(self, config):
        if self.profile == 'standard':
            return await super().create_container(config)
        # Some compatible APIs accept HostConfig.Runtime and silently ignore
        # it. Translate the *same* fixed policy to Libpod's SpecGenerator.
        host = config['HostConfig']
        spec = dict(
            name=self.name, image=config['Image'], oci_runtime='runsc',
            entrypoint=config['Entrypoint'], command=config['Cmd'], labels=config['Labels'],
            user=config['User'], work_dir=config['WorkingDir'], create_working_dir=True,
            terminal=False, privileged=False, cap_drop=host['CapDrop'], no_new_privileges=True,
            read_only_filesystem=True, read_write_tmpfs=False, base_hosts_file='none',
            netns=dict(nsmode='none'), ipcns=dict(nsmode='private'), pidns=dict(nsmode='private'),
            healthconfig=config['Healthcheck'], shm_size=host['ShmSize'], log_configuration=dict(driver='none'),
            resource_limits=dict(cpu=dict(quota=host['CpuQuota'], period=host['CpuPeriod']),
                                 memory=dict(limit=host['Memory'], swap=host['MemorySwap']),
                                 pids=dict(limit=host['PidsLimit'])),
            mounts=[dict(destination=path, type='tmpfs', source='tmpfs', options=options.split(','))
                    for path, options in host['Tmpfs'].items()],
        )
        return await self.request('POST', '/v4.0.0/libpod/containers/create', 'CONTAINER_CREATE_FAILED', json=spec)

    async def capabilities_dropped(self, info):
        # Compatible inspect reports "oci" and expands ALL. Verify the exact
        # runtime name and empty capability sets against the immutable ID.
        response = await self.request('GET', f'/v4.0.0/libpod/containers/{self.container_id}/json',
                                      'SECURITY_POLICY_UNSUPPORTED')
        native = response.json()
        allowed = ('runsc',) if self.profile == 'sandboxed' else ('crun', 'runc')
        if native.get('Id') != self.container_id or native.get('OCIRuntime') not in allowed:
            raise ExecutionError('SECURITY_POLICY_UNSUPPORTED')
        if self.profile == 'sandboxed':
            host = info['HostConfig']
            required = {'nosuid', 'nodev', 'noexec', 'size=16m', 'mode=1777'}
            if (host.get('PidMode') != 'private' or host.get('IpcMode') != 'private'
                    or host.get('ShmSize') != 16 * 1024 * 1024
                    or any(not required.issubset(opts.split(',')) for opts in host['Tmpfs'].values())
                    or (info['Config'].get('Healthcheck') or {}).get('Test') not in (None, ['NONE'])):
                raise ExecutionError('SECURITY_POLICY_UNSUPPORTED')
        self.oci_runtime = native['OCIRuntime']
        return all(key in native and native[key] in (None, []) for key in ('EffectiveCaps', 'BoundingCaps'))
