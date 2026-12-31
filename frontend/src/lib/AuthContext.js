'use client';
import { createContext, useContext, useState, useEffect, useCallback } from 'react';

const AuthContext = createContext(null);

export function AuthProvider({ children }) {
  const [user, setUser] = useState(null);
  const [organization, setOrganization] = useState(null);
  const [department, setDepartment] = useState(null);
  const [users, setUsers] = useState([]);
  const [departments, setDepartments] = useState([]);
  const [deptMeetingIds, setDeptMeetingIds] = useState([]);
  const [loading, setLoading] = useState(true);

  const saveSession = useCallback((currUser, activeOrg, activeDept, allUsers = null, allDepts = null) => {
    setUser(currUser);
    setOrganization(activeOrg);
    setDepartment(activeDept);

    if (allUsers) {
      setUsers(allUsers);
      sessionStorage.setItem('saas_users', JSON.stringify(allUsers));
    }
    if (allDepts) {
      setDepartments(allDepts);
      sessionStorage.setItem('saas_depts', JSON.stringify(allDepts));
    }

    if (currUser) {
      sessionStorage.setItem('saas_current_user', JSON.stringify(currUser));
    } else {
      sessionStorage.removeItem('saas_current_user');
    }
    if (activeOrg) {
      sessionStorage.setItem('saas_org', JSON.stringify(activeOrg));
    } else {
      sessionStorage.removeItem('saas_org');
    }
    if (activeDept) {
      sessionStorage.setItem('saas_dept', JSON.stringify(activeDept));
    } else {
      sessionStorage.removeItem('saas_dept');
    }
  }, []);

  const initIframeSession = useCallback(async (iframeToken) => {
    if (!iframeToken) return false;
    try {
      const res = await fetch('/api/auth/iframe-session', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ iframe_session_token: iframeToken }),
      });
      if (!res.ok) {
        console.error('Failed to initialize PocketMate iframe session');
        return false;
      }
      const data = await res.json();
      saveSession(data.user, data.organization, data.department, data.users, data.departments);
      return true;
    } catch (err) {
      console.error('Error initializing PocketMate iframe session:', err);
      return false;
    }
  }, [saveSession]);

  // Load session from URL token, sessionStorage, or PocketMate postMessage
  useEffect(() => {
    let mounted = true;

    const bootstrap = async () => {
      try {
        const params = new URLSearchParams(window.location.search);
        const hashParams = new URLSearchParams(window.location.hash.replace(/^#/, ''));
        const urlToken =
          params.get('iframe_session_token') ||
          params.get('token') ||
          hashParams.get('iframe_session_token') ||
          hashParams.get('token');

        if (urlToken) {
          const ok = await initIframeSession(urlToken);
          // Clean token from URL
          window.history.replaceState({}, '', window.location.pathname);
          if (ok && mounted) {
            setLoading(false);
            return;
          }
        }

        const storedCurrentUser = sessionStorage.getItem('saas_current_user');
        const storedOrg = sessionStorage.getItem('saas_org');
        const storedDept = sessionStorage.getItem('saas_dept');
        const storedUsers = sessionStorage.getItem('saas_users');
        const storedDepts = sessionStorage.getItem('saas_depts');

        if (storedCurrentUser) {
          if (mounted) {
            setUser(JSON.parse(storedCurrentUser));
            if (storedOrg) setOrganization(JSON.parse(storedOrg));
            if (storedDept) setDepartment(JSON.parse(storedDept));
            if (storedUsers) setUsers(JSON.parse(storedUsers));
            if (storedDepts) setDepartments(JSON.parse(storedDepts));
          }
        }
      } catch (e) {
        console.error('Error loading session:', e);
      } finally {
        if (mounted) {
          setLoading(false);
        }
      }
    };

    bootstrap();

    const allowedOrigin = process.env.NEXT_PUBLIC_POCKETMATE_ORIGIN;
    const handleMessage = async (event) => {
      if (allowedOrigin && allowedOrigin !== '*' && event.origin !== allowedOrigin) {
        return;
      }
      const data = event.data;
      if (!data || typeof data !== 'object') return;

      const incomingToken =
        data.iframe_session_token ||
        (data.type === 'POCKETMATE_SESSION' || data.type === 'POCKETMATE_AUTH'
          ? data.token || data.iframe_session_token
          : null);

      if (incomingToken) {
        await initIframeSession(incomingToken);
        if (mounted) setLoading(false);
      }
    };

    window.addEventListener('message', handleMessage);

    // Notify parent PocketMate window that Meeting Agent iframe is ready
    try {
      if (window.self !== window.top && window.parent) {
        window.parent.postMessage({ type: 'MEETING_AGENT_READY' }, '*');
      }
    } catch (e) {
      // Ignore cross-origin frame access errors
    }

    return () => {
      mounted = false;
      window.removeEventListener('message', handleMessage);
    };
  }, [initIframeSession]);

  // Sync active department meetings from the backend database
  useEffect(() => {
    if (!department?.id) {
      setDeptMeetingIds([]);
      return;
    }
    fetch(`/api/departments/${department.id}/meetings`)
      .then((r) => r.json())
      .then((data) => {
        if (data?.meeting_ids) {
          setDeptMeetingIds(data.meeting_ids);
        }
      })
      .catch((err) => console.error('Failed to fetch department meetings', err));
  }, [department?.id]);

  const logout = () => {
    saveSession(null, null, null);
    sessionStorage.removeItem('saas_users');
    sessionStorage.removeItem('saas_depts');
    setUsers([]);
    setDepartments([]);
  };

  const createDepartment = async (name) => {
    if (!organization) throw new Error('No active organization');
    const res = await fetch(`/api/departments?organization_id=${organization.id}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name }),
    });
    if (!res.ok) {
      const errData = await res.json();
      throw new Error(errData.detail || 'Failed to create department');
    }
    const newDept = await res.json();

    const updatedDepts = [...departments, newDept];
    setDepartments(updatedDepts);
    sessionStorage.setItem('saas_depts', JSON.stringify(updatedDepts));
    return newDept;
  };

  const createUser = async (username, name, email, role, targetDeptId) => {
    if (!organization) throw new Error('No active organization');

    const dbRole = role === 'admin' ? 'admin' : 'employee';

    const res = await fetch(`/api/users?organization_id=${organization.id}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        username,
        name: name || username,
        email: email || null,
        role: dbRole,
        department_id: targetDeptId || null,
      }),
    });
    if (!res.ok) {
      const errData = await res.json();
      throw new Error(errData.detail || 'Failed to create user');
    }
    const createdData = await res.json();

    const { one_time_token: _ott, ...userRecord } = createdData;
    const updatedUsers = [...users, userRecord];
    setUsers(updatedUsers);
    sessionStorage.setItem('saas_users', JSON.stringify(updatedUsers));
    return createdData;
  };

  const switchDepartment = async (deptId) => {
    const dept = departments.find((d) => d.id === deptId);
    if (dept) {
      const res = await fetch(`/api/users/${user.id}/department`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ department_id: deptId }),
      });
      if (!res.ok) {
        throw new Error('Failed to update department');
      }
      setDepartment(dept);
      sessionStorage.setItem('saas_dept', JSON.stringify(dept));

      const updatedUser = { ...user, departmentId: deptId };
      setUser(updatedUser);
      sessionStorage.setItem('saas_current_user', JSON.stringify(updatedUser));

      const updatedUsers = users.map((u) => (u.id === user.id ? { ...u, departmentId: deptId } : u));
      setUsers(updatedUsers);
      sessionStorage.setItem('saas_users', JSON.stringify(updatedUsers));
    }
  };

  const deleteUserInContext = async (userId) => {
    const res = await fetch(`/api/users/${userId}`, {
      method: 'DELETE',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        admin_user_id: user.id,
      }),
    });
    if (!res.ok) {
      const errData = await res.json();
      throw new Error(errData.detail || 'Failed to delete user');
    }
    const updatedUsers = users.filter((u) => u.id !== userId);
    setUsers(updatedUsers);
    sessionStorage.setItem('saas_users', JSON.stringify(updatedUsers));
  };

  const deleteDepartmentInContext = async (deptId) => {
    const res = await fetch(`/api/departments/${deptId}`, {
      method: 'DELETE',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        admin_user_id: user.id,
      }),
    });
    if (!res.ok) {
      const errData = await res.json();
      throw new Error(errData.detail || 'Failed to delete department');
    }
    const updatedDepts = departments.filter((d) => d.id !== deptId);
    setDepartments(updatedDepts);
    sessionStorage.setItem('saas_depts', JSON.stringify(updatedDepts));

    const updatedUsers = users.map((u) => (u.departmentId === deptId ? { ...u, departmentId: null } : u));
    setUsers(updatedUsers);
    sessionStorage.setItem('saas_users', JSON.stringify(updatedUsers));
  };

  const assignUserDepartmentInContext = async (userId, deptId) => {
    const res = await fetch(`/api/users/${userId}/department`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ department_id: deptId }),
    });
    if (!res.ok) {
      const errData = await res.json();
      throw new Error(errData.detail || 'Failed to assign department');
    }
    const updatedUsers = users.map((u) => (u.id === userId ? { ...u, departmentId: deptId } : u));
    setUsers(updatedUsers);
    sessionStorage.setItem('saas_users', JSON.stringify(updatedUsers));
  };

  const linkMeetingToDepartment = async (meetingId, deptId) => {
    await fetch(`/api/departments/${deptId}/meetings`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ meeting_id: meetingId }),
    });
    if (deptId === department?.id) {
      setDeptMeetingIds((prev) => [...prev, meetingId]);
    }
  };

  const getDepartmentMeetingIds = () => deptMeetingIds;

  const isMeetingInDepartment = (meetingId) => deptMeetingIds.includes(meetingId);

  const activeOrgUsers = users.filter((u) => u.organizationId === organization?.id);
  const activeOrgDepartments = departments.filter((d) => d.organizationId === organization?.id);

  return (
    <AuthContext.Provider
      value={{
        user,
        organization,
        department,
        users: activeOrgUsers,
        departments: activeOrgDepartments,
        deptMeetingIds,
        loading,
        logout,
        createDepartment,
        createUser,
        switchDepartment,
        linkMeetingToDepartment,
        getDepartmentMeetingIds,
        isMeetingInDepartment,
        deleteUserInContext,
        deleteDepartmentInContext,
        assignUserDepartmentInContext,
      }}
    >
      {children}
    </AuthContext.Provider>
  );
}

export function useAuth() {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error('useAuth must be used within AuthProvider');
  return ctx;
}
