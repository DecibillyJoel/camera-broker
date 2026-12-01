/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Thin lifetime/accounting wrapper: vb2_vmalloc still allocates the pages.
 * Standard vb2 VMA references retain the wrapper and underlying allocation.
 * Accounting survives queue destruction and forked/retained mappings.
 * Each account reserves one largest-plane staging slot until final destruction,
 * so a fully allocated queue can still accept SUBMIT under byte limits. */
static DEFINE_MUTEX(cb_memory_lock);
static u64 cb_memory_bytes;

struct cb_account {
	struct kref ref;
	u64 bytes, staging_reserve;
};

static struct cb_account *cb_queue_account(struct vb2_buffer *vb);

static void cb_account_free(struct kref *ref)
{
	struct cb_account *a = container_of(ref, struct cb_account, ref);

	mutex_lock(&cb_memory_lock);
	cb_memory_bytes -= a->staging_reserve;
	mutex_unlock(&cb_memory_lock);
	kfree(a);
}

static void cb_account_put(struct cb_account *a)
{
	kref_put(&a->ref, cb_account_free);
}

static int cb_charge(struct cb_account *a, unsigned long bytes)
{
	int ret = 0;
	u64 reserve;

	mutex_lock(&cb_memory_lock);
	reserve = max_t(u64, a->staging_reserve, bytes) - a->staging_reserve;
	if (a->bytes + bytes + reserve > CB_CLIENT_MEMORY_LIMIT ||
	    cb_memory_bytes + bytes + reserve > CB_TOTAL_MEMORY_LIMIT)
		ret = -ENOMEM;
	else {
		a->bytes += bytes + reserve;
		a->staging_reserve += reserve;
		cb_memory_bytes += bytes + reserve;
	}
	mutex_unlock(&cb_memory_lock);
	return ret;
}

static void cb_uncharge(struct cb_account *a, unsigned long bytes)
{
	mutex_lock(&cb_memory_lock);
	a->bytes -= bytes;
	cb_memory_bytes -= bytes;
	mutex_unlock(&cb_memory_lock);
}

struct cb_memory {
	void *vmalloc;
	void *vaddr;
	unsigned long size;
	struct cb_account *account;
	refcount_t users;
	struct vb2_vmarea_handler handler;
};

static void cb_memory_put(void *priv)
{
	struct cb_memory *m = priv;

	if (!refcount_dec_and_test(&m->users))
		return;
	vb2_vmalloc_memops.put(m->vmalloc);
	cb_uncharge(m->account, m->size);
	cb_account_put(m->account);
	kfree(m);
	module_put(THIS_MODULE);
}

static void *cb_memory_alloc(struct vb2_buffer *vb, struct device *dev,
			     unsigned long size)
{
	struct cb_account *a = cb_queue_account(vb);
	struct cb_memory *m;
	int ret;

	size = PAGE_ALIGN(size);
	ret = cb_charge(a, size);
	if (ret)
		return ERR_PTR(ret);
	m = kzalloc(sizeof(*m), GFP_KERNEL);
	if (!m) {
		ret = -ENOMEM;
		goto uncharge;
	}
	m->vmalloc = vb2_vmalloc_memops.alloc(vb, dev, size);
	if (IS_ERR(m->vmalloc)) {
		ret = PTR_ERR(m->vmalloc);
		kfree(m);
		goto uncharge;
	}
	__module_get(THIS_MODULE);
	kref_get(&a->ref);
	m->account = a;
	m->size = size;
	m->vaddr = vb2_vmalloc_memops.vaddr(vb, m->vmalloc);
	refcount_set(&m->users, 1);
	m->handler.refcount = &m->users;
	m->handler.put = cb_memory_put;
	m->handler.arg = m;
	return m;
uncharge:
	cb_uncharge(a, size);
	return ERR_PTR(ret);
}

static void *cb_memory_vaddr(struct vb2_buffer *vb, void *priv)
{
	return ((struct cb_memory *)priv)->vaddr;
}

static unsigned int cb_memory_users(void *priv)
{
	return refcount_read(&((struct cb_memory *)priv)->users);
}

static int cb_memory_mmap(void *priv, struct vm_area_struct *vma)
{
	struct cb_memory *m = priv;
	int ret;

	if (vma->vm_end - vma->vm_start > m->size)
		return -EINVAL;
	ret = remap_vmalloc_range(vma, m->vaddr, 0);
	if (ret)
		return ret;
	vm_flags_set(vma, VM_DONTEXPAND | VM_DONTDUMP);
	vma->vm_private_data = &m->handler;
	vma->vm_ops = &vb2_common_vm_ops;
	vma->vm_ops->open(vma);
	return 0;
}

static const struct vb2_mem_ops cb_memory_ops = {
	.alloc = cb_memory_alloc,
	.put = cb_memory_put,
	.vaddr = cb_memory_vaddr,
	.num_users = cb_memory_users,
	.mmap = cb_memory_mmap,
};
