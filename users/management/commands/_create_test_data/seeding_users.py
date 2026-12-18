
from django.contrib.auth import get_user_model

# Import models
from users.models import Student

CustomUser = get_user_model()


class UserSeedMixin:
    """Seed admins, students and customers."""

    def create_users(self):
        """Create test users"""
        self.stdout.write('Creating users...')

        # Create admin user (or get existing one)
        self.admin, created = CustomUser.objects.get_or_create(
            username='admin',
            defaults={
                'email': 'admin@example.com',
                'first_name': 'Admin',
                'last_name': 'User',
                'user_type': 'admin',
                'is_staff': True,
                'is_superuser': True,
            }
        )
        if created:
            self.admin.set_password('admin123')
            self.admin.save()
        else:
            self._ensure_user_type(self.admin, 'admin')

        # Create student users
        students_data = [
            {
                'email': 'john.doe@student.edu',
                'username': 'johndoe',
                'first_name': 'John',
                'last_name': 'Doe',
                'bio': 'Computer Science major, love coding and tech gadgets.'
            },
            {
                'email': 'jane.smith@student.edu',
                'username': 'janesmith',
                'first_name': 'Jane',
                'last_name': 'Smith',
                'bio': 'Business major, interested in entrepreneurship.'
            },
            {
                'email': 'mike.wilson@student.edu',
                'username': 'mikewilson',
                'first_name': 'Mike',
                'last_name': 'Wilson',
                'bio': 'Engineering student, selling old textbooks and equipment.'
            },
            {
                'email': 'sarah.brown@student.edu',
                'username': 'sarahbrown',
                'first_name': 'Sarah',
                'last_name': 'Brown',
                'bio': 'Art major, love creative projects and design.'
            },
            {
                'email': 'alex.johnson@student.edu',
                'username': 'alexjohnson',
                'first_name': 'Alex',
                'last_name': 'Johnson',
                'bio': 'Psychology major, interested in human behavior.'
            }
        ]

        self.students = []
        for student_data in students_data:
            user, created = CustomUser.objects.get_or_create(
                username=student_data['username'],
                defaults={
                    'email': student_data['email'],
                    'first_name': student_data['first_name'],
                    'last_name': student_data['last_name'],
                    'user_type': 'student'
                }
            )
            if created:
                user.set_password('student123')
                user.save()
            else:
                self._ensure_user_type(user, 'student')

            # Update the Student profile created by signal
            student_profile, _ = Student.objects.get_or_create(user=user)
            student_profile.bio = student_data['bio']
            student_profile.save()

            self.students.append(user)

        # Create customer users
        customers_data = [
            {
                'email': 'customer1@example.com',
                'username': 'customer1',
                'first_name': 'Robert',
                'last_name': 'Davis',
            },
            {
                'email': 'customer2@example.com',
                'username': 'customer2',
                'first_name': 'Emily',
                'last_name': 'Taylor',
            }
        ]

        self.customers = []
        for customer_data in customers_data:
            user, created = CustomUser.objects.get_or_create(
                username=customer_data['username'],
                defaults={
                    'email': customer_data['email'],
                    'first_name': customer_data['first_name'],
                    'last_name': customer_data['last_name'],
                    'user_type': 'customer'
                }
            )
            if created:
                user.set_password('customer123')
                user.save()
            else:
                self._ensure_user_type(user, 'customer')
            self.customers.append(user)

        self.stdout.write(f'Created {len(self.students)} students and {len(self.customers)} customers')

    @staticmethod
    def _ensure_user_type(user, user_type):
        """Correct a user's role on reruns: get_or_create defaults only apply once.

        Superusers are never demoted: their role stays admin unless the seed
        itself is creating an admin.
        """
        if user.is_superuser and user_type != 'admin':
            return user
        if user.user_type != user_type:
            user.user_type = user_type
            user.save(update_fields=['user_type'])
        return user
